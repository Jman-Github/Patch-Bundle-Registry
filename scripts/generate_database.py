"""Generate immutable catalog snapshots from private release/extraction inputs."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from functools import cache, lru_cache
from operator import itemgetter
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode, urlparse

try:
    from scripts.extraction_policy import (
        INVENTORY_RETIREMENT_PENDING,
        history_patch_inventory,
        is_internal_patch,
        parser_revision,
        patch_completeness_current,
        valid_extraction_record,
        valid_patch_list,
    )
    from scripts.git_hosts import hosts
    from scripts.git_hosts import normalize_source as normalize_repository
    from scripts.historical_cache import (
        artifact_time,
        empty_extraction_proof,
        normalize_snapshot_bundles,
        retained_inventory,
        retired_inventories,
    )
    from scripts.history_files import atomic_write, read_index, snapshot_observations
    from scripts.release_assets import (
        BUNDLE_TYPES,
        auxiliary_bundle,
        cached_bundle_family,
        cached_bundle_issue,
        can_recover_inventory,
        canonical_bundle_type,
        catalog_file_hash,
        digest_matches,
        extraction_matches_asset,
        observed_file_hash,
        provider_digest_key,
        sha256_value,
        valid_file_hash,
    )
    from scripts.release_history import (
        reconcile_release,
        release_is_prerelease,
        restore_observations,
        timestamp_rank,
    )
    from scripts.snapshot_retention import apply_retention, published_snapshots, retention_plan
except ModuleNotFoundError:
    from extraction_policy import (
        INVENTORY_RETIREMENT_PENDING,
        history_patch_inventory,
        is_internal_patch,
        parser_revision,
        patch_completeness_current,
        valid_extraction_record,
        valid_patch_list,
    )
    from git_hosts import hosts
    from git_hosts import normalize_source as normalize_repository
    from historical_cache import (
        artifact_time,
        empty_extraction_proof,
        normalize_snapshot_bundles,
        retained_inventory,
        retired_inventories,
    )
    from history_files import atomic_write, read_index, snapshot_observations
    from release_assets import (
        BUNDLE_TYPES,
        auxiliary_bundle,
        cached_bundle_family,
        cached_bundle_issue,
        can_recover_inventory,
        canonical_bundle_type,
        catalog_file_hash,
        digest_matches,
        extraction_matches_asset,
        observed_file_hash,
        provider_digest_key,
        sha256_value,
        valid_file_hash,
    )
    from release_history import (
        reconcile_release,
        release_is_prerelease,
        restore_observations,
        timestamp_rank,
    )
    from snapshot_retention import apply_retention, published_snapshots, retention_plan

try:
    from scripts.source_policy import (
        channel_input_path,
        disabled_sources,
        source_channels,
        unavailable_sources,
        write_extraction_policy,
    )
except ModuleNotFoundError:
    from source_policy import (
        channel_input_path,
        disabled_sources,
        source_channels,
        unavailable_sources,
        write_extraction_policy,
    )

ROOT = Path(__file__).resolve().parents[1]
PATCH_METADATA_SCHEMA_VERSION = 3


def inventory_owner(status, data):
    """Match the parser's exact list binding, even when the inventory needs a migration."""
    verified = status.get("status") == "verified"
    if verified and not valid_recorded_runtime(status.get("runtime")):
        return None
    direct = verified and status.get("patch_list_hash") is not None
    checksum = status.get("patch_list_hash" if direct else "retained_audit_list_hash")
    if not checksum or checksum != digest(data):
        return None
    observed = status.get("file_hash")
    owner = observed if direct else status.get("retained_audit_file_hash")
    if status.get("status") == INVENTORY_RETIREMENT_PENDING and owner is not None:
        observed = None
    if owner is None and status.get("status") != "artifact_digest_mismatch":
        owner = observed  # Earlier same-binary retries stored just the list hash.
    if not valid_file_hash(owner):
        return None
    provider = status.get("provider_digest")
    if observed is not None and (
        not valid_file_hash(observed) or owner.lower() != observed.lower()
        or not digest_matches(provider, observed, provider)
    ):
        return None
    return owner.lower()


def merge_retirements(target, updates):
    for owner, stamp in updates.items():
        if owner not in target or timestamp_rank(stamp) > timestamp_rank(target[owner]):
            target[owner] = stamp


def remember_retirements(groups, key, status, prior=None):
    if prior:
        merge_retirements(groups.setdefault(key, {}), prior)
    pending = status.get("status") == INVENTORY_RETIREMENT_PENDING
    cutoffs = retired_inventories(status)
    owner = status.get("retained_audit_file_hash")
    if pending and valid_file_hash(owner):
        stamp = status.get("attempted_at")
        merge_retirements(cutoffs, {owner.lower(): stamp if isinstance(stamp, str) else None})
    if cutoffs:
        merge_retirements(groups.setdefault(key, {}), cutoffs)


def snapshot_inventory_evidence(history):
    # Published IDs are reused across replacements. Match the asset, not the ID
    # of whichever channel supplied the last publication.
    groups, observations = {}, {}
    for item in history.values():
        row = item["bundle"]
        provider = row.get("provider_digest")
        if not isinstance(provider, str | None):
            continue
        key = (
            row["source_id"], row["version"], row["download_url"], row["bundle_type"],
            provider_digest_key(provider),
        )
        remember_retirements(groups, key, item)
        owner = catalog_file_hash(row)
        # A runtime failure can retain a genuine download hash. It confirms the
        # artifact identity, not the contents or freshness of a patch list.
        if owner:
            stamp = artifact_time(item, row.get("patch_refresh_attempted_at"))
        elif isinstance(item.get("last_observed_artifact"), dict):
            prior = item["last_observed_artifact"]
            owner, stamp = prior.get("file_hash"), prior.get("attempted_at")
        else:
            continue
        # Undated legacy hashes identify the previous bytes but cannot clear a cutoff.
        if valid_file_hash(owner) and (
            key not in observations
            or timestamp_rank(stamp) > timestamp_rank(observations[key]["attempted_at"])
        ):
            observations[key] = {
                "file_hash": owner.lower(),
                "attempted_at": stamp if isinstance(stamp, str) else None,
            }
    return groups, observations


def reconcile_retirements(cutoffs, observation, current, retained=()):
    # A failed inspection can confirm the bytes of an older, independently verified list.
    # Compare all channels before dropping a proof or recording a sibling's replacement.
    downloads = {}
    for owner, stamp in current:
        if owner and not retired_inventory(cutoffs, owner, None, stamp):
            merge_retirements(downloads, {owner.lower(): stamp if isinstance(stamp, str) else None})
    latest = max(downloads.values(), key=timestamp_rank, default=None)
    # A timeout can preserve a bound list but cannot confirm its bytes. A different
    # download supersedes that owner even if the timeout itself happened later.
    if downloads:
        for owner in retained:
            if owner and owner not in downloads:
                merge_retirements(cutoffs, {owner: latest})
    for owner, stamp in downloads.items():
        if timestamp_rank(stamp) < timestamp_rank(latest):
            cutoffs[owner] = latest
        else:
            cutoffs.pop(owner, None)

    # A sibling can repeat a cutoff after the bytes were seen again. A
    # timeout must neither undo that observation nor move it past a newer cutoff.
    if not observation:
        return None
    owner = observation["file_hash"]
    if owner in cutoffs:
        if timestamp_rank(observation["attempted_at"]) <= timestamp_rank(cutoffs[owner]):
            return None
        del cutoffs[owner]
    return observation


def retired_inventory(retired_at, observed, owner, attempted_at):
    # A later timeout is not a new observation of the retained binary.
    key = (observed or owner or "").lower()
    return key in retired_at and (
        not observed or timestamp_rank(attempted_at) <= timestamp_rank(retired_at[key])
    )


def read_patch_input(path, key, version, download, family, provider_digest, prior=None):
    status = read_json(path.with_name(f"{key}-extraction.json"), {})
    if not valid_extraction_record(status) or not extraction_matches_asset(
        status, version, download, family
    ):
        status = {}
    # Read once so ownership checks and parsing see identical bytes.
    try:
        data = path.with_name(f"{key}-patches-list.json").read_bytes()
        # The parser records both sides of a list replacement before the atomic rename.
        # Resolve it against the surviving bytes without granting verified status.
        pending = status.get("pending_inventory")
        if (
            isinstance(pending, dict) and status.get("status") != "verified"
            and not status.get("terminal") and valid_file_hash(status.get("file_hash"))
            and pending.get("list_hash") == digest(data)
            and type(pending.get("completeness_version", 0)) is int
        ):
            status.update(
                retained_audit_list_hash=pending["list_hash"],
                retained_audit_file_hash=status["file_hash"], retained_audit_unattributed=False,
                fallback_patch_count=pending.get("fallback_patch_count"),
                completeness_version=pending.get("completeness_version", 0),
            )
        if prior:
            observed = observed_file_hash(
                status.get("file_hash"), provider_digest, status.get("status"),
                status.get("provider_digest"),
            )
            if (
                observed and retired_inventory(
                    prior, observed, None, artifact_time(status, status.get("attempted_at"))
                )
                and not inventory_owner(status, data)
            ):
                # An independent edit no longer belongs to the old proof. Its record can
                # still retire other inventories even though it cannot verify this list.
                status = {
                    "status": "unverified", "retired_inventories": retired_inventories(status),
                }
        checksum = sha256_value(provider_digest)
        if checksum or status.get("status") == INVENTORY_RETIREMENT_PENDING:
            owner = inventory_owner(status, data)
            if owner and status.get("status") == INVENTORY_RETIREMENT_PENDING:
                return status, b"", {}
            if owner and checksum and owner != checksum:
                # Discovery can replace an artifact before the historical queue reaches it.
                # The checksum rules out the old bytes, but is not a download observation.
                return {
                    **status, "status": INVENTORY_RETIREMENT_PENDING, "file_hash": None,
                    "runtime": None, "terminal": False, "retained_audit_file_hash": owner,
                }, b"", {}
        return status, data, json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return status, b"", {}


def current_patch_schema(version):
    return type(version) is int and version == PATCH_METADATA_SCHEMA_VERSION


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return default


def encoded(value, *, sort_keys=True):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n").encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def runtime_config_hash(root):
    config = root / "config/patcher-runtimes.json"
    return digest(config.read_bytes() if config.is_file() else b"")


def _worker_java_home():
    for key in ("CATALOG_WORKER_JAVA_HOME", "JAVA_HOME_21_X64", "JAVA_HOME"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return os.path.realpath(value) if os.path.exists(value) else value
    java = shutil.which("java")
    if java:
        resolved = Path(os.path.realpath(java))
        home = resolved.parent.parent if resolved.parent.name.lower() == "bin" else resolved.parent
        return str(home)
    return ""


def runtime_fingerprint(root, *, revision=None):
    files = (
        root / "config/patcher-runtimes.json",
        root / "bundle-parser/build/runtime-classpaths.json",
    )
    java_home = _worker_java_home()
    return digest(
        b"".join(path.read_bytes() for path in files if path.is_file())
        + (revision or parser_revision(root)).encode()
        + java_home.encode()
    )


def _failure_environment(root):
    revision = parser_revision(root)
    installed = (root / "bundle-parser/build/runtime-classpaths.json").is_file()
    fingerprint = runtime_fingerprint(root, revision=revision) if installed else None
    return runtime_config_hash(root), revision, fingerprint


def valid_recorded_runtime(value):
    # Legacy verified records can omit attribution to a particular runtime.
    return value is None or (isinstance(value, str) and bool(value.strip()))


def paused_failure(root, status, raw, family, *, environment=_failure_environment):
    if not (
        status.get("terminal") is True
        and status.get("status") != "verified"
        and valid_file_hash(status.get("file_hash"))
        and canonical_bundle_type(status.get("bundle_type")) == family
        and status.get("failure_fingerprint")
    ):
        return False
    # Before runtime preparation on a fresh runner, compare only portable inputs.
    config_hash, revision, fingerprint = environment(root)
    return (
        status.get("runtime_config_hash") == config_hash
        and status.get("parser_revision") == revision
        and (fingerprint is None or status["failure_fingerprint"] == fingerprint)
        and digest_matches(
            raw.get("provider_digest"), status["file_hash"], status.get("provider_digest")
        )
    )


def normalize_source(value, root=ROOT):
    return normalize_repository(value, root)


def public_patch_options(options):
    """Project keyed publisher options without changing the checksummed extraction list."""
    if not isinstance(options, dict):
        return options
    return [
        option if isinstance(option.get("key"), str) and option["key"].strip()
        else {**option, "key": key}
        for key, option in options.items() if isinstance(option, dict)
    ]


def packages_for(patch):
    def valid_name(name):
        return isinstance(name, str) and bool(name.strip())

    value = patch.get("compatiblePackages")
    if isinstance(value, dict):
        entries = ({"name": name, "versions": versions} for name, versions in value.items())
    elif isinstance(value, list):
        entries = value
    else:
        return []

    result = []
    for item in entries:
        if isinstance(item, str):
            name, versions = item, None
        elif isinstance(item, dict):
            alias = item.get("packageName")
            name = alias if valid_name(alias) else item.get("name")
            versions = item.get("versions")
            if "versions" not in item and "targets" in item:
                targets = item["targets"]
                versions = [
                    target["version"] for target in targets
                    if isinstance(target, dict) and target.get("version") is not None
                    and (not isinstance(target["version"], str) or target["version"].strip())
                ] if isinstance(targets, list) else []
        else:
            continue
        if not valid_name(name):
            continue

        normalized = []
        if versions is not None:
            values = versions if isinstance(versions, list) else [versions]
            normalized = [
                str(version) for version in values
                if isinstance(version, str | int | float) and not isinstance(version, bool)
            ]
            if not normalized:
                continue
        result.append({"name": name, "versions": normalized})
    return result


def javascript_lower_texts(pages):
    """Use JavaScript case conversion for the Worker's Unicode search postings."""
    if not pages:
        return {}
    script = (
        "let data='';process.stdin.setEncoding('utf8');"
        "process.stdin.on('data',chunk=>data+=chunk);"
        "process.stdin.on('end',()=>{const pages=JSON.parse(data);"
        "process.stdout.write(JSON.stringify(Object.fromEntries("
        "Object.entries(pages).map(([page,texts])=>"
        "[page,texts.map(text=>text.toLowerCase())]))));});"
    )
    try:
        result = subprocess.run(  # noqa: S603 - fixed Node command, input passed over stdin
            ["node", "-e", script],  # noqa: S607 - Node provisioned by project workflows
            input=json.dumps(pages, ensure_ascii=False),
            capture_output=True,
            check=True,
            encoding="utf-8",
            timeout=60,
        )
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("Node.js is required to build Unicode search postings") from exc
    return json.loads(result.stdout)


def snapshot_history(output, snapshot):
    if not isinstance(snapshot, str) or not re.fullmatch(r"snapshots/[a-f0-9]{24}", snapshot):
        return {}
    history = read_json(output / snapshot / "history.json", {})
    return normalize_snapshot_bundles(history) if isinstance(history, dict) else {}


def restore_catalog_cache(root=ROOT):
    """Restore current channel inputs from the last committed, trusted snapshot."""
    write_extraction_policy(root)
    manifest = read_json(root / "database/manifest.json", {})
    snapshot = manifest.get("snapshot", "")
    if not re.fullmatch(r"snapshots/[a-f0-9]{24}", snapshot):
        return
    history = snapshot_history(root / "database", snapshot)
    availability = read_json(root / "database" / snapshot / "availability.json", {})
    missing_channels = {
        (row["source_id"], row["channel"])
        for row in availability.get("missing", [])
        if row.get("reason") == "no_release"
    }
    inventory = read_json(root / "config/sources.json", {})
    if not isinstance(inventory, dict):
        return
    inventory = source_channels(inventory, root)
    try:
        from scripts.historical_cache import (
            load_history_indexes,
            newly_observed_channel,
            reconcile_channel_artifact,
            restore_bundle_files,
            restore_history,
        )
    except ModuleNotFoundError:
        from historical_cache import (
            load_history_indexes,
            newly_observed_channel,
            reconcile_channel_artifact,
            restore_bundle_files,
            restore_history,
        )
    history_dir = root / "internal/cache/history"
    if not (history_dir / "sources.json").exists():
        load_history_indexes(root, inventory)
    observations = restore_observations(history_dir / "releases.json", root / "database" / snapshot)
    catalog_sources = read_json(root / "database" / snapshot / "sources.json", [])
    active_urls = {
        normalize_source(item["patches"], root).lower()
        for item in inventory.values()
        if isinstance(item, dict) and item.get("patches")
    }
    channel_selections = restore_history(
        root,
        history,
        {item["id"]: item for item in catalog_sources if item["url"].lower() in active_urls},
        observations=observations,
    )
    cache = root / "internal/cache/bundles"
    discovery_path = cache / "discovery-status.json"
    discovery = read_json(discovery_path, {})
    previous_discovery = discovery.copy()
    previous_observations = None
    for key, settings in inventory.items():
        if not isinstance(settings, dict) or not isinstance(settings.get("patches"), str):
            continue
        source = normalize_source(settings["patches"], root).lower()
        source_id = digest(source.encode())[:16]
        channel = (
            "latest"
            if settings.get("latest")
            else "dev" if settings.get("prerelease") else "stable"
        )
        base = re.sub(r"-(latest|stable|dev)$", "", key)
        folder = cache / f"{base}-patch-bundles"
        raw_path = channel_input_path(folder, key)
        if (source_id, channel) in missing_channels and key not in discovery:
            if observations.get(source) and raw_path.is_file():
                if previous_observations is None:
                    previous_observations = snapshot_observations(root / "database" / snapshot)
                if newly_observed_channel(
                    read_json(raw_path), channel, observations[source],
                    previous_observations.get(source, {}),
                ):
                    continue
            discovery[key] = "no_matching_release"
        if discovery.get(key) == "no_matching_release":
            continue
        patch_path = folder / f"{key}-patches-list.json"
        status_path = folder / f"{key}-extraction.json"
        local = list_proof = None
        if raw_path.exists():
            proof = read_json(status_path)
            if not (
                isinstance(proof, dict) and proof.get("status") == "verified"
                and proof.get("file_hash") and proof.get("patch_list_hash")
            ):
                continue
            try:
                raw = json.loads(raw_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError, RecursionError):
                raw = None
            if isinstance(raw, dict) and raw:
                local, list_proof = raw, proof
                try:
                    with patch_path.open("rb") as stream:
                        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
                    if checksum == proof["patch_list_hash"]:
                        continue
                except FileNotFoundError:
                    pass
        item = next(
            (
                item
                for item in history.values()
                if item["bundle"]["source_id"] == source_id
                and channel in item["bundle"]["channels"]
            ),
            None,
        )
        if item is None:
            continue
        bundle = dict(item["bundle"])
        if not reconcile_release(bundle, source, observations):
            continue
        if source in observations and channel != "latest" and (
            bool(bundle["is_prerelease"]) != (channel == "dev")
        ):
            continue
        asset = source_id, bundle["version"], bundle["download_url"]
        if asset in channel_selections and not reconcile_channel_artifact(
            channel_selections[asset], bundle, item
        ):
            continue
        restored = restore_bundle_files(
            item, bundle, local, raw_path, patch_path, status_path,
            encode=encoded, list_proof=list_proof,
        )
        if restored and local is None:
            discovery.setdefault(key, bundle.get("release_status", "unverified"))
    if discovery != previous_discovery:
        atomic_write(discovery_path, encoded(discovery))
    write_extraction_policy(root)


def stable_refresh_attempts(output, previous_path, bundles, summaries):
    """Keep published refresh-attempt times when nothing else in a bundle changed.

    Every run records new extraction attempts. history.json keeps the fresh time for
    the pipeline, but rewriting unchanged public bundle files made each publication
    upload and verify about a thousand objects. D1 records already apply this rule.
    """
    field = "patch_refresh_attempted_at"
    if not re.fullmatch(r"snapshots/[a-f0-9]{24}", previous_path or ""):
        return bundles
    # Detail files equal their bundles.json summary without detail_file. The
    # summary index is part of every run's restored refresh inputs.
    published = {
        row["id"]: row
        for row in read_json(output / previous_path / "bundles.json", [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    summary_rows = {row["id"]: row for row in summaries}

    def without(row, *extra):
        return {key: value for key, value in row.items() if key not in (field, *extra)}

    result = {}
    for key, bundle in bundles.items():
        result[key] = bundle
        old = published.get(key)
        if old is None or old.get(field) == bundle.get(field):
            continue
        if without(old, "detail_file") != without(bundle):
            continue
        # Copy, so history.json still records the fresh attempt time.
        stable = without(bundle)
        if field in old:
            stable[field] = old[field]
        result[key] = stable
        if key in summary_rows:
            summary_rows[key].pop(field, None)
            if field in old:
                summary_rows[key][field] = old[field]
    return result


def write_snapshot(output, files):
    """Stage each JSON file without keeping a second, serialized catalog in memory."""
    return write_snapshot_items(output, files.items())


def write_snapshot_items(output, items):
    """Allow recovery to release each public file before loading private history."""
    snapshots = (output / "snapshots").resolve()
    if not snapshots.is_relative_to(output.resolve()):
        raise ValueError("Snapshot directory escaped database output")
    snapshots.mkdir(parents=True, exist_ok=True)
    metadata = {}
    # Same filesystem as the destination for atomic rename; Git ignores interrupted builds.
    with TemporaryDirectory(dir=snapshots, prefix=".staging-") as folder:
        staged = Path(folder) / "snapshot"
        for name, value in items:
            relative = Path(name)
            if relative.anchor or ".." in relative.parts:
                raise ValueError("Expected a relative snapshot file name")
            path = staged / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            compact = name.startswith((
                "graphql-", "changelogs.json", "search-v2/", "search-short/",
                "search-unicode-v2/", "search-unicode-short/", "patch-bundle-index.json",
                "patch-package-counts.json", "patch-name-ids.json",
            ))
            if name == "history.json" and isinstance(value, Path):
                # Reindexing a publication must preserve the original private payload byte for byte.
                shutil.copyfile(value, path)
            else:
                with path.open("w", encoding="utf-8", newline="\n") as stream:
                    json.dump(
                        value, stream, ensure_ascii=False, sort_keys=name != "history.json",
                        indent=None if compact else 2, separators=(",", ":") if compact else None,
                    )
                    stream.write("\n")
            with path.open("rb") as stream:
                metadata[name] = {
                    "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                    "bytes": path.stat().st_size,
                }
            value = None
        hashes = {name: row["sha256"] for name, row in metadata.items()}
        generation = digest(encoded(hashes))[:24]
        target = snapshots / generation
        if target.resolve() != target:
            raise ValueError("Snapshot generation resolves to a different destination")
        if not target.exists():
            staged.rename(target)
        else:
            # Rebuilds also repair incomplete or corrupt snapshots of the same generation.
            for name, row in metadata.items():
                path = target / name
                if path.resolve() != path:
                    raise ValueError("Snapshot file resolves to a different destination")
                if path.is_file() and path.stat().st_size == row["bytes"]:
                    with path.open("rb") as stream:
                        if hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"]:
                            continue
                path.parent.mkdir(parents=True, exist_ok=True)
                (staged / name).replace(path)
    del metadata["history.json"]  # Private history affects the generation, not the public index.
    return generation, metadata


def recoverable_app_packages(output, previous_path, bundles):
    # The compact restore's private history can still describe the failed extraction.
    # Its public summaries describe the inventories actually recovered at publication.
    def release(row):
        return row.get("source_id"), row.get("version"), bool(row.get("is_prerelease"))

    missing = {
        release(row): row for row in bundles.values() if row.get("metadata_status") == "missing"
    }
    if not missing or not re.fullmatch(r"snapshots/[a-f0-9]{24}", previous_path or ""):
        return set()
    packages = set()
    for prior in read_json(output / previous_path / "bundles.json", []):
        if not isinstance(prior, dict) or (row := missing.get(release(prior))) is None:
            continue
        if prior.get("id") != row["id"] and prior.get("download_url") != row["download_url"]:
            continue
        if can_recover_inventory(prior, row):
            packages.update(prior.get("packages", []))
    return packages


def build_database(root=ROOT, *, restore=True):
    # Parser sources and runtime configuration are shared by all bundles in this build.
    failure_environment = cache(_failure_environment)
    normalized_source = cache(normalize_source)
    try:
        from scripts.app_catalog import safe_icon
        from scripts.source_cleanup import clean_inputs, clean_snapshots
    except ModuleNotFoundError:
        from app_catalog import safe_icon
        from source_cleanup import clean_inputs, clean_snapshots
    clean_inputs(root)
    if restore:
        restore_catalog_cache(root)
    config = read_json(root / "config/site.json")
    inventory = read_json(root / "config/sources.json")
    if not isinstance(inventory, dict) or not config:
        raise ValueError("Source inventory and site configuration are required")
    inventory = source_channels(inventory, root)
    output = root / "database"
    previous = read_json(output / "manifest.json", {})
    previous_path = previous.get("snapshot", "")
    history = snapshot_history(output, previous_path)
    previous_retirements, prior_observations = snapshot_inventory_evidence(history)
    snapshot_release_urls = {}
    historical_release_urls = {}
    for item in history.values():
        prior = item["bundle"]
        if prior.get("release_url"):
            snapshot_release_urls.setdefault(
                (prior["source_id"], prior["version"]), prior["release_url"]
            )
    disabled = disabled_sources(inventory, root)
    unavailable = unavailable_sources(inventory, root)
    configured_urls = {
        normalized_source(item["patches"], root).lower()
        for item in inventory.values()
        if isinstance(item, dict) and item.get("patches")
    }
    observations = read_index(root / "internal/cache/history/releases.json")
    observations = {
        url: versions for url, versions in observations.items() if url in configured_urls
    }
    historical_inventory = read_index(root / "internal/cache/history/sources.json")
    inputs = [(key, item, False) for key, item in inventory.items()]
    inputs.extend(
        (key, item, True) for key, item in historical_inventory.items()
        if normalized_source(item["patches"], root).lower() in configured_urls
    )
    inputs.sort(key=itemgetter(0))
    sources, bundles, details = {}, {}, {}
    detail_ranks = {}
    download_times = {}
    inventories = {}
    retirements = {}
    channel_observations = {}
    publisher_fields = ("description", "signature_download_url", "release_url")
    input_bundles = set()
    historical_metadata = {}
    pending_inputs = set()
    deferred_inputs = {}
    latest_history_rows = []
    legacy_categories = {}

    def asset(row):
        return (
            row["source_id"], row["version"], row["download_url"], row["bundle_type"],
            provider_digest_key(row.get("provider_digest")),
        )

    missing, retired = [], []
    run_metadata = read_json(root / "internal/cache/bundle-run-metadata.json", {})
    run = run_metadata.get("bundles") if isinstance(run_metadata, dict) else None
    discovery = read_json(root / "internal/cache/bundles/discovery-status.json", {})
    repository_metadata = read_json(root / "database/repository-metadata.json", {})
    for key, settings, historical in inputs:
        if not isinstance(settings, dict) or not isinstance(settings.get("patches"), str):
            continue
        url = normalized_source(settings["patches"], root)
        source_id = digest(url.lower().encode())[:16]
        base = settings.get("alias") or re.sub(r"-(latest|stable|dev)$", "", key)
        channel = (
            "latest"
            if settings.get("latest")
            else ("dev" if settings.get("prerelease") else "stable")
        )
        parsed = urlparse(url)
        namespace, repo = parsed.path.strip("/").rsplit("/", 1)
        source = sources.setdefault(
            source_id,
            {
                "id": source_id,
                "url": url,
                "host": parsed.hostname,
                "enabled": url.lower() not in disabled,
                "unavailable_reason": unavailable.get(url.lower()),
                "namespace": namespace,
                "repo": repo,
                "aliases": [],
                "bundles": [],
                "source_metadatum": {
                    "owner_name": namespace,
                    "repo_name": repo,
                    "owner_avatar_url": None,
                    "bundle_icon_url": None,
                    "repo_description": None,
                    "repo_stars": None,
                    "repo_pushed_at": None,
                    "is_repo_archived": None,
                },
            },
        )
        enriched = repository_metadata.get(url.lower(), {}).get("source_metadatum")
        if isinstance(enriched, dict):
            source["source_metadatum"].update(
                {key: value for key, value in enriched.items() if key in source["source_metadatum"]}
            )
        if base not in source["aliases"]:
            source["aliases"].append(base)
        if not source["enabled"]:
            continue
        if historical:
            path = root / settings["cache_path"]
            resolved = path.resolve()
            if not resolved.is_relative_to((root / "internal/cache/history").resolve()):
                raise ValueError("Historical input escaped cache directory")
        else:
            folder = root / "internal/cache/bundles" / f"{base}-patch-bundles"
            path = channel_input_path(folder, key)
        raw = read_json(path)
        release_status = "unverified" if historical else discovery.get(key, "unverified")
        if release_status == "no_matching_release":
            missing.append({"source_id": source_id, "channel": channel, "reason": "no_release"})
            continue
        if not isinstance(raw, dict):
            if not historical:
                missing.append(
                    {"source_id": source_id, "channel": channel, "reason": "missing_bundle"}
                )
            continue
        modern = "download_url" in raw
        artifact = raw if modern else raw.get("patches", {})
        if not isinstance(artifact, dict):
            if not historical:
                missing.append(
                    {"source_id": source_id, "channel": channel, "reason": "invalid_bundle"}
                )
            continue
        version = artifact.get("version")
        download = artifact.get("download_url" if modern else "url")
        if any(value is not None and not isinstance(value, str) for value in (version, download)):
            if not historical:
                missing.append(
                    {"source_id": source_id, "channel": channel, "reason": "invalid_bundle"}
                )
            continue
        if not reconcile_release(raw, url, observations):
            continue
        if (
            url.lower() in observations
            and not historical
            and channel != "latest"
            and raw["is_prerelease"] != (channel == "dev")
        ):
            missing.append({"source_id": source_id, "channel": channel, "reason": "no_release"})
            continue
        issue = cached_bundle_issue(raw)
        if issue:
            if not historical:
                missing.append({"source_id": source_id, "channel": channel, "reason": issue})
            continue
        family = cached_bundle_family(raw, download)
        if family not in BUNDLE_TYPES.values():
            if not historical:
                missing.append(
                    {"source_id": source_id, "channel": channel, "reason": "invalid_bundle"}
                )
            continue
        prior = previous_retirements.get((
            source_id, version, download, family, provider_digest_key(raw.get("provider_digest")),
        ))
        status, patch_data, patches = read_patch_input(
            path, key, version, download, family, raw.get("provider_digest"), prior
        )
        runtime = status.get("runtime")
        if not valid_recorded_runtime(runtime):
            status = {**status, "runtime": None}
            if status.get("status") == "verified":
                status["status"] = "unverified"
        file_hash = observed_file_hash(
            status.get("file_hash"), raw.get("provider_digest"), status.get("status"),
            status.get("provider_digest"),
        )
        identity = digest(
            encoded(
                [
                    source_id,
                    version,
                    download,
                    file_hash,
                    raw.get("provider_digest"),
                    family,
                ]
            )
        )[:24]
        input_bundles.add(identity)
        if historical:
            historical_metadata[identity] = raw
            deferred_at = read_json(path.with_name(f"{key}-history-deferred.json"))
            if isinstance(deferred_at, str):
                deferred_inputs[identity] = deferred_at
            if file_hash and status.get("force_pending") is True:
                pending_inputs.add(identity)
        valid = valid_patch_list(patches)
        if not valid:
            patches = {}
        patch_array = patches.get("patches", [])
        same_version = patches.get("version") == version
        # Older extraction could overwrite repeated compatibility entries.
        # Keep its list readable, but re-extract before trusting its compatibility.
        schema_current = current_patch_schema(patches.get("metadata_schema_version"))
        proof = bool(
            valid
            and same_version
            and schema_current
            and patch_completeness_current(
                family, len(patch_array), status.get("completeness_version", 0), patch_array,
                runtime=status.get("runtime"),
            )
            and status.get("status") == "verified"
            and file_hash
            and digest_matches(raw.get("provider_digest"), file_hash, status.get("provider_digest"))
            and status.get("patch_list_hash") == digest(patch_data)
        )
        owner = None
        if valid and same_version and not proof:
            owner = inventory_owner(status, patch_data)
        del patch_data
        paused = not proof and paused_failure(
            root, status, raw, family, environment=failure_environment
        )
        if historical and isinstance(raw.get("release_url"), str) and raw["release_url"]:
            historical_release_urls[source_id, version] = raw["release_url"]
        run_entry = run.get(key) if isinstance(run, dict) and not historical else None
        run_patches = run_entry.get("patches", {}) if isinstance(run_entry, dict) else None
        if (
            not isinstance(run_patches, dict)
            or run_patches.get("version", version) != version
            or run_patches.get("download_url", download) != download
        ):
            run_entry, run_patches = {}, {}
        # Channel files are written before the run summary and can survive an interrupted refresh.
        release_category = raw.get("is_prerelease")
        if not isinstance(release_category, bool):
            release_category = run_entry.get("is_prerelease")
        bundle = bundles.setdefault(
            identity,
            {
                "id": identity,
                "source_id": source_id,
                "bundle_type": family,
                "release_status": release_status,
                "ecosystem": family.split(":")[0].lower(),
                "version": version,
                "created_at": raw.get("created_at"),
                "description": raw.get("description") or "",
                "download_url": download,
                "signature_download_url": raw.get("signature_download_url"),
                "integrations": raw.get("integrations"),
                "file_hash": file_hash,
                "provider_digest": raw.get("provider_digest"),
                "extracted_provider_digest": status.get("provider_digest"),
                "channels": [],
                "import_urls": {},
                "is_prerelease": (
                    release_category if isinstance(release_category, bool)
                    else history.get(identity, {}).get("bundle", {}).get(
                        "is_prerelease",
                        channel == "dev" or release_is_prerelease({"tag_name": version}),
                    )
                ),
                "is_latest": False,
                "metadata_status": "missing",
                "need_patches_update": not (proof or paused),
                "extraction_terminal": paused,
                "patcher_failure_config_hash": status.get("runtime_config_hash"),
                "patcher_parser_revision": status.get("parser_revision"),
                "patch_completeness_version": status.get("completeness_version", 0),
                "runtime_attempts": status.get("runtime_attempts", []),
                "patch_list_available": False,
                "patch_metadata_version": None,
                "patch_metadata_schema_version": 0,
                "patcher_runtime": status.get("runtime"),
                "reseam_bundle": status.get("reseam_bundle"),
                "extraction_status": status.get("status", "unverified"),
                "patch_refresh_attempted_at": status.get("attempted_at"),
                "patcher_failure_fingerprint": status.get("failure_fingerprint"),
                "patch_count": 0,
                "packages": [],
                "release_url": None,
            },
        )
        if url.lower() in observations:
            bundle["is_prerelease"] = raw["is_prerelease"]
        else:
            # Older inputs can keep the only explicit category in a companion registry row.
            flag = release_category
            if flag is None:
                if historical:
                    flag = settings.get("prerelease")
                elif channel != "latest":
                    flag = channel == "dev"
            if isinstance(flag, bool):
                legacy_categories.setdefault(asset(bundle), set()).add(flag)
        if historical and settings.get("is_latest") is True:
            latest_history_rows.append(bundle)
        attempt_rank = timestamp_rank(status.get("attempted_at"))
        if file_hash:
            observed_at = artifact_time(status, status.get("attempted_at"))
            merge_retirements(download_times, {identity: observed_at})
        remember_retirements(retirements, identity, status, prior)
        # Hashless retries can share an ID with a retirement on another channel.
        # Keep the best list for each owner until all channels have been read.
        # Preserve the latest decision separately from the chosen inventory.
        decision = {
            "extraction_status": status.get("status", "unverified"),
            "extracted_provider_digest": status.get("provider_digest"),
            "patcher_runtime": status.get("runtime"),
            "reseam_bundle": status.get("reseam_bundle"),
            "extraction_terminal": paused,
            "patcher_failure_fingerprint": None if proof else status.get("failure_fingerprint"),
            "patcher_failure_config_hash": status.get("runtime_config_hash"),
            "patcher_parser_revision": status.get("parser_revision"),
            "patch_completeness_version": status.get("completeness_version", 0),
            "runtime_attempts": status.get("runtime_attempts", []),
            "need_patches_update": not (proof or paused),
        }
        if attempt_rank > timestamp_rank(bundle["patch_refresh_attempted_at"]):
            bundle.update(decision, patch_refresh_attempted_at=status["attempted_at"])
        if valid:
            # Match ExtractionCache.inventoryBinding. A failed audit keeps its
            # version only for an empty list. Embedded fallback lists are exempt.
            count = status.get("fallback_patch_count")
            jvm = family in ("Morphe:V1", "ReVanced:v21", "ReVanced:v22")
            completeness = status.get("completeness_version", 0)
            if type(completeness) is not int:
                completeness = 0
            audited = proof and jvm and completeness >= 5
            retry = bool(
                jvm and owner
                and status.get("status") not in ("verified", "artifact_digest_mismatch")
                and (file_hash or status.get("file_hash") is None)
                and not (type(count) is int and count == len(patch_array))
                and (patch_array or completeness >= 5)
            )
            # A later observation can carry a v5 list that missed subtypes only
            # visible to a different patcher. Prefer the cross-runtime audit.
            cross_runtime = audited and completeness >= 6
            rank = (
                audited or retry, proof, same_version, cross_runtime, attempt_rank, not historical,
            )
            choices = inventories.setdefault(identity, {})
            if owner not in choices or rank >= choices[owner][0]:
                # Equal ranks favor the last matching input, including across owners.
                choices.pop(owner, None)
                unattributed = (
                    status.get("runtime") is None if status.get("status") == "verified"
                    else status.get("retained_audit_unattributed") is True
                )
                choices[owner] = (
                    rank, patches, (owner, count, unattributed), decision,
                )
        if not historical:
            if not bundle["created_at"]:
                bundle["created_at"] = raw.get("created_at")
            metadata = {field: raw[field] for field in publisher_fields if field in raw}
            channel_url = metadata.get("release_url")
            if not isinstance(channel_url, str) or not channel_url:
                metadata["release_url"] = run_patches.get("release_url")
            metadata["integrations"] = raw.get("integrations")
            channel_observations.setdefault(identity, []).append((release_status, metadata))
            if channel not in bundle["channels"]:
                bundle["channels"].append(channel)
            bundle["import_urls"][channel] = (
                config["api"].rstrip("/")
                + ("/api/reseam/bundle?" if family == "Reseam" else "/api/v3/bundle?")
                + urlencode(
                    {
                        "source_url": url,
                        "version": "latest",
                        "channel": {"latest": "any", "stable": "stable", "dev": "prerelease"}[
                            channel
                        ],
                    }
                )
            )
            if channel == "stable":
                bundle["is_prerelease"] = False
        if identity not in source["bundles"]:
            source["bundles"].append(identity)
    for identity, item in history.items():
        if item["bundle"]["source_id"] not in sources:
            continue
        bundle = item["bundle"].copy()
        bundle["file_hash"] = catalog_file_hash(bundle)
        if auxiliary_bundle({"url": bundle.get("download_url", "")}):
            retired.append(identity)
            continue
        if not reconcile_release(bundle, sources[bundle["source_id"]]["url"], observations):
            retired.append(identity)
            continue
        if identity not in bundles:
            remember_retirements(retirements, identity, item)
            download_times[identity] = artifact_time(item, bundle.get("patch_refresh_attempted_at"))
            if sources[bundle["source_id"]]["enabled"]:
                bundle.update(channels=[], is_latest=False, import_urls={})
            retained_patches = history_patch_inventory(item)
            details[identity] = retained_patches or []
            if retained_patches is None:
                bundle.update(
                    metadata_status="missing", patch_list_available=False, patch_count=0,
                    patch_metadata_version=None, patch_metadata_schema_version=0,
                    need_patches_update=not bundle.get("extraction_terminal"),
                )
            elif bundle["metadata_status"] == "verified":
                bound = (
                    bundle["file_hash"]
                    and bundle.get("extraction_status") == "verified"
                    and bundle.get("patch_list_available", True) is True
                    and valid_recorded_runtime(bundle.get("patcher_runtime"))
                    and bundle.get("patch_metadata_version") == bundle["version"]
                    and digest_matches(
                        bundle.get("provider_digest"), bundle["file_hash"],
                        bundle.get("extracted_provider_digest"),
                    )
                )
                if not (
                    bound and current_patch_schema(bundle.get("patch_metadata_schema_version"))
                    and patch_completeness_current(
                        bundle["bundle_type"], len(retained_patches),
                        bundle.get("patch_completeness_version", 0), retained_patches,
                        runtime=bundle.get("patcher_runtime"),
                    )
                ):
                    bundle.update(
                        metadata_status="unverified", patch_count=0,
                        need_patches_update=not bundle.get("extraction_terminal"),
                    )
                    # A metadata migration revokes verification, not ownership. A clean
                    # runner still needs the checksum to retire the list on replacement.
                    if bound and "retained_audit_list_hash" not in item:
                        item.update(retained_inventory(
                            bundle, retained_patches, bundle["file_hash"], None,
                            unattributed=bundle.get("patcher_runtime") is None,
                        ))
            bundles[identity] = bundle
            sources[bundle["source_id"]]["bundles"].append(identity)

    # Upstream upserts one record per source/version/release category. Keep the
    # previously published ID while replacing its artifact and extraction proof.
    groups = {}
    for key, bundle in bundles.items():
        checksum = bundle.get("provider_digest")
        if legacy_categories and (checksum is None or isinstance(checksum, str)):
            flags = legacy_categories.get(asset(bundle))
            if flags and len(flags) == 1:
                bundle["is_prerelease"] = next(iter(flags))
        group = (bundle["source_id"], bundle["version"], bool(bundle["is_prerelease"]))
        groups.setdefault(group, []).append(key)
    latest_history = {
        (row["source_id"], row["version"], bool(row["is_prerelease"]))
        for row in latest_history_rows
    }
    canonical, canonical_details, canonical_inputs = {}, {}, set()
    pending_history = set()
    retained_lists = {}
    for keys in groups.values():
        # The historical registry contains the asset currently selected by
        # discovery, even if a channel still has an older extraction input.
        selected_asset = max(
            keys,
            key=lambda key: (
                key in historical_metadata,
                key in input_bundles,
                "latest" in bundles[key]["channels"],
                bool(bundles[key]["channels"]),
            ),
        )
        selected_identity = asset(bundles[selected_asset])
        matching_assets = [key for key in keys if asset(bundles[key]) == selected_identity]
        # The other channel can still hold an older proof for the same URL.
        # A subsequent observation of those bytes can confirm them again.
        retired_at = {}
        for key in matching_assets:
            merge_retirements(retired_at, retirements.get(key, {}))
        # Snapshot rows with malformed digests have no matching observation.
        checksum = selected_identity[-1]
        last_observation = None
        if isinstance(checksum, str | None):
            retained_owners = {
                owner for key in matching_assets if not bundles[key]["file_hash"]
                for owner in inventories.get(key, {}) if owner
            }
            # D1 retains patches across a hashless retry even if the local list is gone.
            # Use the prior snapshot's private identity, not the retry timestamp.
            prior_observation = prior_observations.get(selected_identity)
            if prior_observation and any(
                history[key].get("last_observed_artifact") == prior_observation
                for key in keys
                if key in history and asset(history[key]["bundle"]) == selected_identity
            ):
                retained_owners.add(prior_observation["file_hash"])
            last_observation = reconcile_retirements(
                retired_at, prior_observation,
                ((bundles[key]["file_hash"], download_times.get(key))
                 for key in matching_assets if key in input_bundles),
                retained_owners,
            )
        # A failed download can retain a bound list without observing the file.
        # Let a sibling's actual download confirm its owner, never its contents
        # or the time of the download. Keep the sibling's ID and observation.
        retained_retries = {}
        for key in matching_assets:
            if bundles[key]["file_hash"]:
                continue
            for owner, choice in inventories.get(key, {}).items():
                rank = choice[0]
                if rank[0] and owner not in retired_at and (
                    owner not in retained_retries or rank > retained_retries[owner][0]
                ):
                    retained_retries[owner] = choice
        candidates = []
        inventory_owners = {}
        for key in matching_assets:
            row = bundles[key]
            observed = row["file_hash"]
            if retired_inventory(retired_at, observed, None, download_times.get(key)):
                continue
            candidates.append(key)
            if key not in input_bundles:
                continue
            chosen = retained_retries.get(observed.lower()) if observed else None
            for owner, choice in inventories.pop(key, {}).items():
                if not observed and owner in retired_at:
                    continue
                if chosen is None or choice[0] >= chosen[0]:
                    chosen = choice
            if chosen is None:
                continue
            rank, patches, inventory_owners[key], decision = chosen
            audit, proof, same_version, *_ = rank
            if proof:
                row.update(decision)
            elif audit and row["extraction_status"] == "verified":
                # The retry owns the list, but its timeout did not observe the
                # provider revision of the successful download.
                row.update(decision, extracted_provider_digest=row["extracted_provider_digest"])
            items = patches["patches"]
            freshness = "verified" if proof else "unverified" if same_version else "stale"
            row.update(
                metadata_status=freshness,
                patch_metadata_version=patches.get("version"),
                patch_metadata_schema_version=patches.get("metadata_schema_version", 0),
                # A newer failure can change the retry decision, not this list's audit.
                patch_completeness_version=decision["patch_completeness_version"],
                patch_list_available=True,
                patch_count=len(items) if proof else 0,
            )
            if (
                inventory_owners[key][0]
                and row["extraction_status"] == INVENTORY_RETIREMENT_PENDING
            ):
                # Do not restore the surviving owner's list as a pending deletion.
                row["extraction_status"] = decision["extraction_status"]
            detail_ranks[key] = rank
            details[key] = items

        def observed_rank(key):
            row = bundles[key]
            return (
                timestamp_rank(download_times.get(key, row.get("patch_refresh_attempted_at"))),
                "latest" in row["channels"],
                bool(row["channels"]),
            )

        observed = [key for key in candidates if key in input_bundles and bundles[key]["file_hash"]]
        latest_key = max(observed, key=observed_rank) if observed else None
        latest_observation = bundles.get(latest_key)
        # A publisher checksum still identifies the expected binary when all local
        # downloads failed. Reuse matching proof from an earlier snapshot if present.
        if latest_observation is not None:
            observed_hash = latest_observation["file_hash"].lower()
        else:
            observed_hash = checksum if valid_file_hash(checksum) else None
        if observed_hash is not None:
            candidates = [
                key for key in candidates
                if (bundles[key]["file_hash"] or "").lower() == observed_hash
                and (
                    latest_observation is not None or bundles[key]["metadata_status"] == "verified"
                )
            ] or candidates
        selected = max(
            candidates, default=selected_asset,
            key=lambda key: (
                key in input_bundles,
                # Equivalent checksums can produce distinct public IDs. Apply the
                # same export-audit priority as for aliases sharing one ID.
                detail_ranks.get(key, (False,))[0],
                bundles[key]["metadata_status"] == "verified",
                detail_ranks.get(key, ()),
                "latest" in bundles[key]["channels"],
                bool(bundles[key]["channels"]),
            ),
        )
        previous_keys = [key for key in keys if key in history]
        retained = (
            max(
                previous_keys,
                key=lambda key: (
                    bool(history[key]["bundle"].get("is_latest")),
                    bool(history[key]["bundle"].get("channels")),
                    history[key]["bundle"]["metadata_status"] == "verified",
                ),
            )
            if previous_keys
            else selected
        )
        bundle = bundles[selected].copy()
        if not candidates:
            # Conflicting aliases can retire each other at the same instant.
            # Keep the release and its ID, but neither disputed extraction.
            bundle.update(
                empty_extraction_proof(), metadata_status="missing", need_patches_update=True,
                patch_list_available=False, patch_count=0, packages=[],
                patch_metadata_version=None, patch_metadata_schema_version=0,
            )
            details.pop(selected, None)
        # Only a newer observation of the retired bytes cancels their cutoff.
        # Keep other cutoffs for later retries, even when the replacement verified.
        if bundle["file_hash"]:
            retired_at.pop(bundle["file_hash"].lower(), None)
        elif last_observation and candidates:
            retained_lists[retained] = {"last_observed_artifact": last_observation}
        if retired_at:
            retained_lists.setdefault(retained, {})["retired_inventories"] = retired_at
            # D1 can retain patches through a timeout that erased the old row's hash.
            # Once a replacement is verified, an unrelated old cutoff must not remove
            # that replacement's inventory during the next provider outage.
            prior = history.get(retained)
            resolved = (
                prior and asset(prior["bundle"]) == selected_identity
                and not prior["bundle"].get("inventory_retirement_pending")
                and retired_inventories(prior) == retired_at
            )
            if bundle["metadata_status"] != "verified" and not resolved:
                bundle["inventory_retirement_pending"] = True
        # Different aliases of the same bytes can have different retry decisions.
        # A newer download confirms the hash, not the age of a paused decision.
        latest_attempt = max(
            (bundles[key] for key in observed if key in candidates),
            key=lambda row: timestamp_rank(row.get("patch_refresh_attempted_at")), default=None,
        )
        if latest_attempt is not None and timestamp_rank(
            latest_attempt["patch_refresh_attempted_at"]
        ) > timestamp_rank(bundle["patch_refresh_attempted_at"]):
            if (bundle["metadata_status"] != "verified"
                    and latest_attempt["extraction_status"] != "verified"):
                # The cached inventory can outlive the failure that supplied it.
                # Another failure can change the retry decision. A proof for a
                # different list cannot verify this one or clear its audit.
                for field in (
                    "extraction_status", "extracted_provider_digest", "patcher_runtime",
                    "reseam_bundle", "extraction_terminal", "patcher_failure_fingerprint",
                    "patcher_failure_config_hash", "patcher_parser_revision",
                    "runtime_attempts", "need_patches_update",
                ):
                    bundle[field] = latest_attempt[field]
            bundle["patch_refresh_attempted_at"] = latest_attempt["patch_refresh_attempted_at"]
        observed_at = download_times.get(latest_key or selected)
        if bundle["file_hash"] and timestamp_rank(observed_at) > timestamp_rank(
            bundle.get("patch_refresh_attempted_at")
        ):
            retained_lists.setdefault(retained, {})["artifact_observed_at"] = observed_at
        release = bundle["source_id"], bundle["version"]
        # Integrations are channel metadata, independent of which cache supplied
        # the selected binary's extraction proof.
        historical_raw = historical_metadata.get(selected_asset, {})
        publisher_inputs = [historical_raw]
        current = [key for key in matching_assets if key in channel_observations]
        channel_date = None
        if current:
            ranked_channels = sorted(current, key=observed_rank, reverse=True)
            channel_date = bundles[ranked_channels[0]]["created_at"]
            discovery_rows = sorted(
                (row for key in current for row in channel_observations[key]),
                key=lambda row: (row[0] == "available", row[0] != "unverified"),
                reverse=True,
            )
            bundle["release_status"] = discovery_rows[0][0]
            # Among equally fresh lookups, retain the existing channel and alias precedence.
            bundle["integrations"] = next(
                data["integrations"] for key in ranked_channels
                for status, data in reversed(channel_observations[key])
                if status == bundle["release_status"]
            )
            preferred_statuses = {"available"}
            if sources[bundle["source_id"]]["url"].lower() not in observations:
                # With no upstream inventory, history may just be a restored copy of the
                # last publication. Standalone edits to current channel inputs take precedence.
                preferred_statuses.add("unverified")
            publisher_inputs = (
                [data for status, data in discovery_rows if status in preferred_statuses]
                + [historical_raw]
                + [data for status, data in discovery_rows if status not in preferred_statuses]
            )
        # Rank by the provider date even when a previous snapshot supplied the verified patches.
        bundle["created_at"] = (
            historical_raw.get("created_at") or channel_date or bundle["created_at"]
        )
        # Publisher edits can change or clear these fields without changing the patch binary.
        for field in ("description", "signature_download_url"):
            values = (raw[field] for raw in (*publisher_inputs, bundle) if field in raw)
            bundle[field] = next((value for value in values if isinstance(value, str | None)), None)
        if (
            isinstance(bundle["signature_download_url"], str)
            and bundle["signature_download_url"].strip().casefold() == "n/a"
        ):
            bundle["signature_download_url"] = None
        bundle["description"] = bundle["description"] or ""
        release_urls = (data.get("release_url") for data in publisher_inputs)
        bundle["release_url"] = (
            next((url for url in release_urls if isinstance(url, str) and url), None)
            or historical_release_urls.get(release)
            or snapshot_release_urls.get(release)
        )
        bundle["id"] = retained
        bundle["channels"] = sorted(
            {channel for key in matching_assets for channel in bundles[key]["channels"]}
        )
        bundle["import_urls"] = {
            channel: url
            for key in matching_assets
            for channel, url in bundles[key]["import_urls"].items()
        }
        # Forced historical work can exceed one runner's extraction budget. A local
        # historical record supersedes the snapshot, even if a channel supplied the proof.
        local_history = [key for key in matching_assets if key in historical_metadata]
        # Keep queue order private. A cooldown does not change the last artifact observation.
        if local_history:
            deferrals = (deferred_inputs.get(key) for key in local_history)
        else:
            deferrals = (
                history[key].get("history_deferred_at") for key in previous_keys
                if asset(history[key]["bundle"]) == selected_identity
            )
        deferred_at = max(
            (stamp for stamp in deferrals if isinstance(stamp, str) and stamp.isascii()),
            key=timestamp_rank, default=None,
        )
        if deferred_at and timestamp_rank(deferred_at) > float("-inf"):
            retained_lists.setdefault(retained, {})["history_deferred_at"] = deferred_at
        selected_hash = (bundle["file_hash"] or "").lower()
        if selected_hash and local_history:
            if any(key in pending_inputs and bundles[key]["file_hash"].lower() == selected_hash
                   for key in local_history):
                pending_history.add(retained)
        elif selected_hash and any(
            history[key].get("force_pending") is True
            and asset(history[key]["bundle"]) == selected_identity
            and (catalog_file_hash(history[key]["bundle"]) or "").lower() == selected_hash
            for key in previous_keys
        ):
            pending_history.add(retained)
        canonical[retained] = bundle
        canonical_details[retained] = details.get(selected, [])
        # Ownership follows the selected list, not the ID retained from an older generation.
        if selected in input_bundles:
            canonical_inputs.add(retained)
            owner, count, unattributed = inventory_owners.get(selected, (None, None, False))
        else:
            owner = history[selected].get("retained_audit_file_hash")
            count = history[selected].get("fallback_patch_count")
            unattributed = history[selected].get("retained_audit_unattributed") is True
        if owner:
            binding = retained_inventory(
                bundle, canonical_details[retained], owner, count, unattributed=unattributed,
            )
            if selected in input_bundles or binding.get("retained_audit_list_hash") == (
                history[selected].get("retained_audit_list_hash")
            ):
                retained_lists.setdefault(retained, {}).update(binding)
    bundles, details, input_bundles = canonical, canonical_details, canonical_inputs
    for source in sources.values():
        source["bundles"] = [
            key for key, bundle in bundles.items() if bundle["source_id"] == source["id"]
        ]

    # History can survive without a restored extraction input. Runtime changes
    # must still make its paused failures eligible in the published catalog.
    for bundle in bundles.values():
        if not valid_recorded_runtime(bundle.get("patcher_runtime")):
            bundle["patcher_runtime"] = None
        if bundle.get("extraction_terminal"):
            status = {
                "terminal": True,
                "status": bundle["extraction_status"],
                "file_hash": bundle["file_hash"],
                "bundle_type": bundle["bundle_type"],
                "provider_digest": bundle.get("extracted_provider_digest"),
                "failure_fingerprint": bundle.get("patcher_failure_fingerprint"),
                "runtime_config_hash": bundle.get("patcher_failure_config_hash"),
                "parser_revision": bundle.get("patcher_parser_revision"),
                "completeness_version": bundle.get("patch_completeness_version", 0),
                "runtime_attempts": bundle.get("runtime_attempts", []),
            }
            if not paused_failure(
                root, status, bundle, bundle["bundle_type"], environment=failure_environment
            ):
                bundle.update(extraction_terminal=False, need_patches_update=True)

    # Upstream ranks releases separately for stable and prerelease, across
    # formats. Channel pointers continue to reflect their configured choices.
    def release_time(bundle):
        try:
            parsed = datetime.fromisoformat(str(bundle.get("created_at")).replace("Z", "+00:00"))
            return (
                parsed.replace(tzinfo=UTC).timestamp()
                if parsed.tzinfo is None
                else parsed.timestamp()
            )
        except (TypeError, ValueError, OverflowError):
            return float("-inf")

    def latest_rank(bundle):
        # Match the extraction queue on date ties, including before the first publication.
        release = (bundle["source_id"], bundle["version"], bool(bundle["is_prerelease"]))
        return (
            release_time(bundle),
            bool(bundle["channels"]),
            bundle["id"] in input_bundles,
            release in latest_history,
            bool(history.get(bundle["id"], {}).get("bundle", {}).get("is_latest")),
        )

    newest = {}
    for bundle in bundles.values():
        if not sources[bundle["source_id"]]["enabled"]:
            continue
        bundle["is_latest"] = False
        category = (bundle["source_id"], bool(bundle["is_prerelease"]))
        current = newest.get(category)
        if current is None or latest_rank(bundle) > latest_rank(current):
            newest[category] = bundle
    for bundle in newest.values():
        bundle["is_latest"] = True
    # Keep internal dependency helper metadata in private history/checkpoints, not
    # public patch counts, search results, or app compatibility indexes.
    internal_details, public_positions = {}, {}
    for identity, bundle in bundles.items():
        inventory = details.get(identity, [])
        internal_details[identity] = []
        public_positions[identity] = []
        for position, patch in enumerate(inventory):
            if is_internal_patch(patch, bundle["bundle_type"]):
                internal_details[identity].append(patch)
            else:
                public_positions[identity].append(position)
        public = [inventory[position] for position in public_positions[identity]]
        bundle["packages"] = sorted(
            {package["name"] for patch in public for package in packages_for(patch)}
        )
        bundle.pop("extracted_patch_count", None)
        if bundle["metadata_status"] == "verified":
            bundle["patch_count"] = len(public)
            if internal_details[identity]:
                # Retained D1 rows contain only the public patches.
                bundle["extracted_patch_count"] = len(inventory)

    identifiers = read_json(output / "ids.json", {})
    next_ids = {table: max(mapping.values(), default=0) for table, mapping in identifiers.items()}

    def numeric_id(table, key):
        mapping = identifiers.setdefault(table, {})
        if key not in mapping:
            next_ids[table] = next_ids.get(table, 0) + 1
            mapping[key] = next_ids[table]
        return mapping[key]

    for source in sorted(sources.values(), key=lambda item: item["id"]):
        source["legacy_id"] = numeric_id("source", source["id"])
        # Cached metadata may predate the image URL checks or be reused after a 304.
        metadata = source["source_metadatum"]
        for key in ("owner_avatar_url", "bundle_icon_url"):
            metadata[key] = safe_icon(metadata.get(key))
        metadata.update(
            id=numeric_id("source_metadata", source["id"]), source_fk=source["legacy_id"]
        )
    for bundle in sorted(bundles.values(), key=lambda item: item["id"]):
        if bundle["bundle_type"] != "Reseam":
            bundle.pop("reseam_bundle", None)
        bundle["legacy_id"] = numeric_id("bundle", bundle["id"])
    rows = []
    for identity, patches in sorted(details.items()):
        for position in public_positions[identity]:
            patch = patches[position]
            packages = packages_for(patch)
            rows.append(
                {
                    **patch,
                    "name": patch.get("name"),
                    "hidden": patch.get("hidden", False),
                    "id": f"{identity}:{position}",
                    "legacy_id": numeric_id("patch", f"{identity}:{position}"),
                    "bundle_id": identity,
                    "source_id": bundles[identity]["source_id"],
                    "packages": packages,
                    "metadata_status": bundles[identity]["metadata_status"],
                    "patch_metadata_version": bundles[identity]["patch_metadata_version"],
                }
            )
            for package in packages:
                for version in package["versions"] or [None]:
                    numeric_id("package", package_key(package, version))
    app_metadata = read_json(output / "app-metadata.json", {})
    app_metadata["overrides"] = read_json(root / "config/apps.json", {})
    files = public_indexes(
        config, sources, bundles, rows, identifiers, app_metadata,
        output=output, previous_path=previous_path,
    )
    files["releases.json"] = observations
    run_metadata = read_json(root / "internal/cache/bundle-run-metadata.json", {})
    prior_jobs = (
        read_json(output / previous_path / "refresh-jobs.json", []) if previous_path else []
    )
    timestamp = run_metadata.get("generated_at")
    progress = read_json(root / "internal/cache/refresh-jobs.json", [])
    jobs = prior_jobs
    if timestamp and not progress:
        job_id = digest(timestamp.encode())[:24]
        jobs = [item for item in jobs if item["job_id"] != job_id]
        jobs.append(
            {
                "id": numeric_id("refresh_jobs", job_id),
                "job_id": job_id,
                "job_type": "BUNDLES",
                "status": run_metadata.get("status", "COMPLETED"),
                "started_at": run_metadata.get("started_at", timestamp),
                "completed_at": timestamp,
                "error": run_metadata.get("error"),
            }
        )
    by_id = {row["job_id"]: row for row in jobs}
    for row in progress:
        by_id[row["job_id"]] = {**row, "id": numeric_id("refresh_jobs", row["job_id"])}
    files["refresh-jobs.json"] = [
        {**row, "status": "STARTED" if row["status"] in {"PENDING", "RUNNING"} else row["status"]}
        for row in by_id.values()
    ]
    # Keep catalog metadata deterministic and preserve the extractor's field order in patches.
    # Recovery uses that order to reproduce the bytes covered by a surviving checksum.
    files["history.json"] = {
        key: {
            "bundle": json.loads(json.dumps(bundle, sort_keys=True)),
            **({"force_pending": True} if key in pending_history else {}),
            **retained_lists.get(key, {}),
            "internal_patches": internal_details.get(key, []),
            "patch_positions": public_positions[key],
            "patches": [details[key][position] for position in public_positions[key]],
        }
        for key, bundle in sorted(bundles.items())
    }
    files["availability.json"] = {"missing": missing, "retired_history": retired}
    generation, snapshot_files = write_snapshot(output, files)
    snapshot = f"snapshots/{generation}"
    manifest = {
        "schema_version": 1,
        "generation": generation,
        "snapshot": snapshot,
        "files": snapshot_files,
        "counts": {"sources": len(sources), "bundles": len(bundles), "patches": len(rows)},
    }
    # Retain the immutable Git anchor when a rebuild produces the same files.
    # New generations receive their anchor only after their snapshot is committed.
    reference = previous.get("snapshot_ref")
    if previous.get("generation") == generation and isinstance(reference, str):
        if re.fullmatch(r"[a-f0-9]{40}", reference):
            manifest["snapshot_ref"] = reference
    # Match build_site: only the legacy backend copies snapshot folders into Pages.
    plan = retention_plan(
        output, snapshot, previous_path, published=os.environ.get("CATALOG_BACKEND") != "d1"
    )
    ids_temp = output / "ids.tmp"
    ids_temp.write_bytes(encoded(identifiers))
    ids_temp.replace(output / "ids.json")
    temp = output / "manifest.tmp"
    temp.write_bytes(encoded(manifest))
    temp.replace(output / "manifest.json")
    apply_retention(output, plan)
    retained_packages = recoverable_app_packages(output, previous_path, bundles)
    clean_snapshots(root, retained_packages=retained_packages)
    print(f"Catalog {generation}: {manifest['counts']}")
    return manifest


def package_key(package, version):
    name = package["name"]
    if isinstance(name, str) and len(name) <= 256 and (
        version is None or isinstance(version, str) and len(version) <= 128
    ):
        return _short_package_key(name, version)
    return json.dumps([name, version], separators=(",", ":"))


@lru_cache(maxsize=256)
def _short_package_key(name, version):
    return json.dumps([name, version], separators=(",", ":"))


def add_page(postings, term, page_id):
    # Each scan finishes a page before moving on. Only the last posting can
    # duplicate this page, so we never need a second, set-based index.
    pages = postings.get(term)
    if pages is None:
        postings[term] = [page_id]
    elif not pages or pages[-1] != page_id:
        pages.append(page_id)


def sorted_postings(postings):
    # Numeric page order differs from lexical order past five digits.
    for pages in postings.values():
        pages.sort()
    return dict(sorted(postings.items()))


_TRIGRAM_BUCKETS = tuple(f"{a}-{b}" for a in range(16) for b in range(16))
_BIGRAM_BUCKETS = tuple(f"2-{key}" for key in _TRIGRAM_BUCKETS)
_CHAR_BUCKETS = tuple(f"1-{a}" for a in range(16))
_DEDUP_TEXT_LIMIT = 512
_DEDUP_PAGE_TEXTS = 128


def add_search_text(search, short_search, text, page_id):
    # A bigram and the trigram starting at the same position share a bucket number.
    for char in set(text):
        add_page(short_search.setdefault(_CHAR_BUCKETS[ord(char) % 16], {}), char, page_id)
    for position in range(len(text) - 1):
        pair = text[position : position + 2]
        bucket = (ord(pair[0]) % 16) * 16 + ord(pair[1]) % 16
        add_page(short_search.setdefault(_BIGRAM_BUCKETS[bucket], {}), pair, page_id)
        if position + 2 < len(text):
            add_page(search[_TRIGRAM_BUCKETS[bucket]], text[position : position + 3], page_id)


def public_indexes(
    config, sources, bundles, rows, identifiers, app_metadata, *, output=None, previous_path=""
):
    """Index public rows with reserved IDs, without fabricating private extraction proofs."""
    try:
        from scripts.app_catalog import build_apps
        from scripts.catalog_statistics import patch_statistics
    except ModuleNotFoundError:
        from app_catalog import build_apps
        from catalog_statistics import patch_statistics

    summaries = []
    for bundle in bundles.values():
        files_name = f"bundles/{bundle['id']}.json"
        # Predicates, text extrema and stream cursors use this shared index.
        # Keep the same description as the detail response for SQL comparisons.
        summary = {**bundle, "detail_file": files_name}
        summaries.append(summary)
    files = {
        "sources.json": list(sources.values()),
        "bundles.json": summaries,
    }
    # Load changelog history without transferring release notes or patch compatibility.
    changelog_fields = (
        "id",
        "source_id",
        "version",
        "bundle_type",
        "created_at",
        "is_prerelease",
        "patch_list_available",
        "metadata_status",
    )
    files["changelogs.json"] = {
        "columns": changelog_fields,
        "rows": [
            [bundle.get(field) for field in changelog_fields]
            for bundle in summaries
            if sources[bundle["source_id"]]["enabled"]
            and bundle.get("availability") != "unavailable"
            and (bundle.get("description") or "").strip()
        ],
    }
    # GraphQL scans scalar bundle fields without downloading the growing
    # release descriptions or repeating object keys thousands of times.
    # Keep the full text separately for description filters and projections.
    graphql_columns = (
        "id",
        "legacy_id",
        "source_id",
        "availability",
        "bundle_type",
        "ecosystem",
        "version",
        "created_at",
        "download_url",
        "signature_download_url",
        "file_hash",
        "icon_url",
        "owner_avatar_url",
        "is_prerelease",
        "is_latest",
        "need_patches_update",
        "patcher_failure_fingerprint",
        "metadata_status",
        "patcher_runtime",
        "extraction_status",
        "patch_count",
        "release_status",
        "channels",
        "import_urls",
        "release_url",
    )
    files["graphql-bundles.json"] = {
        "columns": graphql_columns,
        "rows": [[bundle.get(column) for column in graphql_columns] for bundle in summaries],
    }
    files["graphql-bundle-descriptions.json"] = {
        bundle["id"]: bundle.get("description") for bundle in summaries
    }
    # The complete description index is needed for SQL-style comparisons,
    # while projected bundle descriptions can read only a small shard.
    for bundle in summaries:
        shard = int(bundle["legacy_id"]) // 400
        files.setdefault(f"graphql-descriptions/{shard}.json", {})[bundle["id"]] = bundle.get(
            "description"
        )
    # App lookups need release selectors, not every historical changelog.
    app_bundle_fields = (
        "id",
        "source_id",
        "version",
        "bundle_type",
        "ecosystem",
        "created_at",
        "is_latest",
        "is_prerelease",
        "channels",
        "metadata_status",
        "patch_count",
        "packages",
        "detail_file",
    )
    files["app-bundles.json"] = [
        {
            **{field: bundle[field] for field in app_bundle_fields},
            "availability": bundle.get("availability"),
        }
        for bundle in summaries
    ]
    # Manager imports need one source's release selection, not the global history.
    import_fields = (
        "id",
        "source_id",
        "bundle_type",
        "version",
        "created_at",
        "is_latest",
        "is_prerelease",
        "channels",
    )
    for source in sources.values():
        files[f"imports/{source['id']}.json"] = [
            {field: bundles[key][field] for field in import_fields}
            for key in source["bundles"]
            if key in bundles
        ]
    published_details = stable_refresh_attempts(output, previous_path, bundles, summaries)
    files.update({f"bundles/{key}.json": value for key, value in published_details.items()})
    index = {"packages": {}, "bundles": {}, "patch_ids": {}, "pages": []}
    # Two-character buckets prevent common trigrams from creating multi-MB
    # index files, while retaining deterministic shard lookup.
    search = {f"{first}-{second}": {} for first in range(16) for second in range(16)}
    short_search = {}
    unicode_text = {}
    package_page_counts = {}
    patch_name_ids = {}
    rows.sort(key=lambda row: row["legacy_id"])
    public_bundles = {
        key: value for key, value in bundles.items()
        if sources[value["source_id"]]["enabled"] and value.get("availability") != "unavailable"
    }

    def is_public(row):
        return row["bundle_id"] in public_bundles and not is_internal_patch(row)

    public_rows = [row for row in rows if is_public(row)]
    public_packages = set()
    package_records, app_versions = {}, {}
    for row in rows:
        public = is_public(row)
        if "options" in row:
            row["options"] = public_patch_options(row["options"])
        for package in row["packages"]:
            if public:
                app_versions.setdefault(package["name"], set()).update(
                    str(v) for v in package["versions"]
                )
            for version in package["versions"] or [None]:
                key = package_key(package, version)
                if public:
                    public_packages.add(key)
                if key not in package_records:
                    package_records[key] = {
                        "id": identifiers["package"][key],
                        "name": package["name"],
                        "version": version,
                    }
    files["package-records.json"] = sorted(package_records.values(), key=lambda item: item["id"])
    # Public indexes contain only published entities. The private root registry
    # retains numeric reservations so deleted IDs cannot be reassigned.
    public_id_keys = {
        "source": set(sources),
        "source_metadata": set(sources),
        "bundle": set(bundles),
        "patch": {row["id"] for row in rows},
        "package": set(package_records),
    }
    files["ids.json"] = {
        table: {key: value for key, value in mapping.items() if key in public_id_keys[table]}
        for table, mapping in identifiers.items()
        if table in public_id_keys
    }
    del public_id_keys
    applications = build_apps(public_rows, public_bundles, app_metadata)
    files["apps.json"] = applications
    application_lookup = {app["package_name"]: app for app in applications}
    bundle_apps = {key: [] for key in bundles}
    for app in applications:
        for association in app["bundles"]:
            bundle_apps[association["bundle_id"]].append(
                {
                    **{
                        key: app[key]
                        for key in ("package_name", "app_name", "icon_url", "metadata_source")
                    },
                    **association,
                }
            )
    files.update({f"bundle-apps/{key}.json": value for key, value in bundle_apps.items()})
    for row in rows:
        for package in row["packages"]:
            app = application_lookup.get(package["name"], {})
            package.update(
                app_name=app.get("app_name", package["name"]), icon_url=app.get("icon_url")
            )
    for record in package_records.values():
        app = application_lookup.get(record["name"], {})
        record.update(app_name=app.get("app_name", record["name"]), icon_url=app.get("icon_url"))
    # Certify the same visibility rules for statistics, ID/name postings and page counts.
    # Historical package records retain their IDs even when no public patch links to them.
    files["patch-statistics.json"] = {
        **patch_statistics(
            public_rows, public_bundles, config.get("postgres_locale", "en_US.utf8")
        ),
        "public_index_version": 1,
        "excluded_package_ids": sorted(
            record["id"] for key, record in package_records.items() if key not in public_packages
        ),
    }
    del public_rows, public_packages, package_records
    page_size = config.get("page_size", 100)
    for start in range(0, len(rows), page_size):
        page_id = f"patches/{start // page_size:05d}.json"
        page = rows[start : start + page_size]
        files[page_id] = page
        index["pages"].append(page_id)
        # Search postings identify pages, not rows. Deduplicate short identical
        # text within a page, bounded to 128 entries to cap memory; longer or
        # later duplicates are still correct because add_page is idempotent.
        seen_text = set()
        for row in page:
            public = is_public(row)
            if public:
                index["patch_ids"][str(row["legacy_id"])] = [page_id]
                # SQL name = '' cannot match NULL. Keep the two apart before
                # paginating exact-name lookups by their posting lists.
                if row.get("name") is not None:
                    patch_name_ids.setdefault(row["name"], []).append(row["legacy_id"])
            add_page(index["bundles"], row["bundle_id"], page_id)
            for package_name in {package["name"] for package in row["packages"]}:
                add_page(index["packages"], package_name, page_id)
                counts = package_page_counts.setdefault(package_name, {})
                counts.setdefault(page_id, 0)
                if public:
                    counts[page_id] += 1
            # Private postings could exhaust the shard budget before a public match.
            if public:
                original_text = (row.get("name") or "") + " " + (row.get("description") or "")
                # Preserve original text so the Worker can use its own Unicode
                # lowercase tables to find matching pages before loading them.
                if len(original_text) <= _DEDUP_TEXT_LIMIT:
                    if original_text in seen_text:
                        continue
                    if len(seen_text) < _DEDUP_PAGE_TEXTS:
                        seen_text.add(original_text)
                if not original_text.isascii():
                    unicode_text.setdefault(page_id, []).append(original_text)
                add_search_text(search, short_search, original_text.lower(), page_id)
    for bucket, values in search.items():
        files[f"search-v2/{bucket}.json"] = sorted_postings(values)
    for bucket, values in short_search.items():
        files[f"search-short/{bucket}.json"] = sorted_postings(values)
    del search, short_search
    unicode_search = {f"{first}-{second}": {} for first in range(16) for second in range(16)}
    unicode_short = {}
    for page_id, texts in javascript_lower_texts(unicode_text).items():
        for text in texts:
            add_search_text(unicode_search, unicode_short, text, page_id)
    for bucket, values in unicode_search.items():
        files[f"search-unicode-v2/{bucket}.json"] = sorted_postings(values)
    for bucket, values in unicode_short.items():
        files[f"search-unicode-short/{bucket}.json"] = sorted_postings(values)
    for group in ("packages", "bundles"):
        index[group] = sorted_postings(index[group])
    # A query scoped to specific bundles needs only their patch-page locations.
    # The full index also contains patch IDs, packages, and search data.
    files["patch-bundle-index.json"] = index["bundles"]
    files["patch-package-counts.json"] = package_page_counts
    files["patch-name-ids.json"] = patch_name_ids
    files["patch-index.json"] = index
    files["packages.json"] = [
        {
            "name": name,
            "versions": sorted(versions),
            "app_name": application_lookup.get(name, {}).get("app_name", name),
            "icon_url": application_lookup.get(name, {}).get("icon_url"),
        }
        for name, versions in sorted(app_versions.items())
    ]
    return files


def version_site_assets(destination):
    """Keep HTML, styles and the full local module graph on the same release."""
    assets = sorted(
        path
        for path in destination.rglob("*")
        if path.is_file()
        and path.suffix in {".js", ".css", ".json"}
        and path.relative_to(destination).parts[0] != "database"
    )
    if not assets:
        return
    fingerprint = digest(
        encoded(
            [
                [path.relative_to(destination).as_posix(), digest(path.read_bytes())]
                for path in assets
            ]
        )
    )[:16]
    renamed = {path: path.with_name(f"{path.stem}.{fingerprint}{path.suffix}") for path in assets}
    documents = sorted(destination.rglob("*.html")) + [
        path for path in assets if path.suffix in {".js", ".css"}
    ]
    for document in documents:
        content = document.read_text(encoding="utf-8")
        for original, target in renamed.items():
            relative = os.path.relpath(original, document.parent).replace("\\", "/")
            replacement = os.path.relpath(target, document.parent).replace("\\", "/")
            for prefix in ("", "./"):
                for quote in ('"', "'"):
                    content = content.replace(
                        f"{quote}{prefix}{relative}{quote}",
                        f"{quote}{prefix}{replacement}{quote}",
                    )
        renamed.get(document, document).write_text(content, encoding="utf-8")
    # Cached pages from before asset versioning still request the stable URLs.
    # Keep aliases with the same rewritten contents as the versioned assets.
    for original, target in renamed.items():
        if original.suffix == ".json":
            shutil.copyfile(original, target)
        else:
            shutil.copyfile(target, original)


def build_site(root=ROOT):
    destination = root / "site-dist"
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(root / "web", destination)
    shutil.copytree(root / "shared", destination / "shared")
    output = root / "database"
    manifest = read_json(output / "manifest.json")
    public = destination / "database"
    public.mkdir()
    (public / "manifest.json").write_bytes(encoded(manifest))
    for snapshot in (
        []
        if os.environ.get("CATALOG_BACKEND") == "d1"
        else published_snapshots(output, manifest["snapshot"])
    ):
        shutil.copytree(
            snapshot,
            public / "snapshots" / snapshot.name,
            ignore=shutil.ignore_patterns("history.json"),
        )
    config = read_json(root / "config/site.json")
    if os.environ.get("CATALOG_BACKEND") == "d1":
        config["catalog_backend"] = "d1"
    (destination / "config.json").write_bytes(encoded(config))
    (destination / "config").mkdir(exist_ok=True)
    (destination / "config/git-hosts.json").write_bytes(encoded(hosts(root)))
    (destination / "CNAME").write_text(urlparse(config["website"]).hostname + "\n")
    (destination / ".nojekyll").touch()
    version_site_assets(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--site", action="store_true")
    parser.add_argument(
        "--prepare", action="store_true", help="Restore private extraction inputs only"
    )
    args = parser.parse_args()
    if args.prepare:
        restore_catalog_cache()
        raise SystemExit(0)
    build_database()
    if args.site:
        build_site()
