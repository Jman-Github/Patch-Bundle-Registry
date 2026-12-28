"""Cloudflare operations used by reviewed GitHub Actions; never called by ordinary tests."""

import argparse
import gzip
import hashlib
import json
import os
import random
import re
import ssl
import sys
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from scripts.catalog_reconciliation import (
    inherited_tag_hints,
    reconcile_retained_records,
    rediscovered_releases,
    with_tag_lookup,
)
from scripts.catalog_records import catalog_records, encode, record_hash
from scripts.cloudflare_http import (
    diagnose_overload,
    error_details,
    is_d1_overloaded,
    public_status,
    query_error_details,
    retry_after,
)
from scripts.cloudflare_pressure import (
    BulkWrite,
    D1CooldownPending,
    ReplayableWrite,
    VerificationRead,
    WritePressure,
    record_metadata,
)
from scripts.cloudflare_progress import Progress
from scripts.cloudflare_storage import (
    REFRESH_FILES,
    REFRESH_ROOT_FILES,
    BlobCache,
    R2Reader,
    pack_refresh,
    unpack_refresh,
)
from scripts.extraction_policy import is_internal_patch
from scripts.git_hosts import normalize_source
from scripts.history_files import atomic_write
from scripts.refresh_issues import read_issues
from scripts.release_assets import (
    bundle_artifact_changed,
    can_recover_inventory,
    canonical_bundle_type,
    matches_verified_artifact,
)
from scripts.source_cleanup import clean_inputs, clean_snapshots, configured_sources, filter_records
from scripts.source_policy import disabled_sources, source_channels

ROOT = Path(__file__).resolve().parents[1]
INLINE_RECORD_BYTES = 1_500_000
D1_CLEANUP_BATCH_SIZE = 1000
D1_CLEANUP_SCAN_SIZE = 10_000
D1_WRITE_BATCH_SIZE = 1000
D1_CLEANUP_INTERVAL_SECONDS = 1.0
D1_OVERLOAD_ATTEMPTS = 9


def _batch_payload(fragments):
    # Each encode() includes a newline. Keep it in the size estimate but emit it
    # only once, after the array, exactly as encode(rows) would.
    payload = bytearray(b"[")
    for fragment in fragments:
        payload.extend(fragment)
        payload[-1] = ord(",")
    payload[-1:] = b"]\n"
    return payload.decode()


def source_purge_pending(document):
    # Legacy manifests omitted this flag. Never coerce other JSON values to bool.
    pending = document.get("source_purge_pending", False)
    if not isinstance(pending, bool):
        raise ValueError("Invalid source purge state")
    return pending


def document_files(document):
    """Return a generation's complete name-to-digest file index.

    Compact generations store manifest digests once, in ``manifest.files``, and keep
    only files outside the public manifest (such as ``history.json``) separately.
    """
    if "files" in document:
        return document["files"]
    files = {name: metadata["sha256"] for name, metadata in document["manifest"]["files"].items()}
    extra = document.get("extra_files", {})
    if set(extra) & set(files):
        raise ValueError("Snapshot extra file index overlaps the manifest")
    return {**files, **extra}


def compact_file_index(files, manifest):
    """Choose the generation document's file index format.

    Manifest entries already carry each digest, so storing them twice doubles the
    document every API isolate downloads and parses. Workers deployed before this
    format cannot read it: enable it only after deploying the current Worker.
    """
    if os.environ.get("CATALOG_COMPACT_GENERATIONS") != "true":
        return {"files": files}
    extra = {name: digest for name, digest in files.items() if name not in manifest["files"]}
    return {"extra_files": extra}


def merge_ids(*registries):
    merged = {}
    for registry in registries:
        if not isinstance(registry, dict):
            raise ValueError("Invalid catalog ID registry")
        for table, mapping in registry.items():
            if not isinstance(mapping, dict):
                raise ValueError("Invalid catalog ID mapping")
            target = merged.setdefault(table, {})
            owners = {value: key for key, value in target.items()}
            for key, value in mapping.items():
                if type(value) is not int or value < 1:
                    raise ValueError("Invalid catalog numeric ID")
                if (key in target and target[key] != value) or (
                    value in owners and owners[value] != key
                ):
                    raise ValueError("Catalog conflicts with published numeric IDs")
                target[key] = value
                owners[value] = key
    return merged


def public_patch_rows(records, *, snapshot=False, bundle_ids=None):
    return dict(iter_public_patches(records, snapshot=snapshot, bundle_ids=bundle_ids))


def iter_public_patches(records, *, snapshot=False, bundle_ids=None):
    # Snapshot statistics include every published patch for enabled sources.
    # D1 additionally excludes retired bundles and internal patches from older imports.
    enabled = {key for (kind, key), row in records.items() if kind == "source" and row["enabled"]}
    bundles = {
        key for (kind, key), row in records.items()
        if kind == "bundle" and row["source_id"] in enabled
        and (bundle_ids is None or key in bundle_ids)
        and (snapshot or row.get("availability") != "unavailable")
    }
    for (kind, key), row in records.items():
        if (kind == "patch" and row["bundle_id"] in bundles
                and (snapshot or not is_internal_patch(row))):
            yield key, row


def indexes_match(indexed, records, recovered):
    # Recovered pages are rebuilt from the reconciled records. Account for their
    # new rows before comparing, but keep exact equality for every other row.
    if recovered:
        indexed.update(iter_public_patches(records, snapshot=True, bundle_ids=recovered))
    for key, row in iter_public_patches(records):
        if indexed.pop(key, None) != row:
            return False
    return not indexed


def recovery_memory(stage):
    if sys.platform != "linux":
        return
    try:
        with Path("/proc/self/status").open(encoding="ascii", errors="replace") as status:
            rss = next(int(line.split()[1]) for line in status if line.startswith("VmRSS:"))
    except (OSError, StopIteration, ValueError, IndexError):
        return
    print(json.dumps({"cloudflare_memory": {
        "phase": "index_recovered_inventory", "stage": stage, "rss_kib": rss,
    }}), flush=True)


@contextmanager
def parked_inventory(records, recovered, patch_aliases, scratch):
    """Keep only records that recovery reads or edits while rebuilding public indexes."""
    working = {}
    aliases = set(patch_aliases.values())
    path = scratch / "inventory.jsonl.gz"
    try:
        # Write batches so the JSON reader can share field names across related rows.
        # Leave keys in place to preserve iteration order and avoid growing a second map.
        with gzip.open(path, "wb", compresslevel=1) as output:
            batch = []
            for identity in records:
                kind, key = identity
                row = records[identity]
                keep = kind in {"app", "bundle", "package"} or (
                    kind == "patch" and (
                        row["bundle_id"] in recovered or key in aliases
                    )
                )
                if not keep:
                    shared = (
                        kind == "patch" and row.get("compatiblePackages") is row["packages"]
                    )
                    if shared:
                        row = {k: v for k, v in row.items() if k != "compatiblePackages"}
                    batch.append((kind, key, row, shared))
                    records[identity] = None
                    del row
                    if len(batch) == 512:
                        output.write(encode(batch))
                        batch.clear()
                else:
                    working[identity] = row
                    records[identity] = None
            if batch:
                output.write(encode(batch))
                batch.clear()
            row = None
        recovery_memory("before_indexes")
        yield working
        records.update(working)
        with gzip.open(path, "rb") as stream:
            for line in stream:
                for kind, key, restored, shared in json.loads(line):
                    if shared:
                        restored["compatiblePackages"] = restored["packages"]
                    records[kind, key] = restored
        recovery_memory("restored_records")
    finally:
        path.unlink(missing_ok=True)


def missing_bundle_aliases(current, previous):
    """Find the unique verified owner of a rediscovered asset missing its history key."""
    def asset(row):
        return (
            row["source_id"], row["version"], bool(row.get("is_prerelease")),
            canonical_bundle_type(row.get("bundle_type")), row.get("download_url"),
        )

    # The generator selects one asset per source, version and release category.
    # A rollback can leave a numeric reservation without a history key. A published
    # row owns its key even if its first extraction has not succeeded yet.
    if not previous:
        return {}
    missing = {}
    for (kind, key), row in current.items():
        if kind != "bundle" or (kind, key) in previous:
            continue
        if row.get("metadata_status") == "verified":
            if row.get("patch_list_available") is False:
                continue
        elif row.get("metadata_status") != "missing" or row.get("patch_list_available"):
            continue
        identity = asset(row)
        missing[identity] = key if identity not in missing else None
    if not missing:
        return {}
    matches = {}
    protected = set()
    for (kind, key), row in previous.items():
        if kind == "patch":
            protected.add(row["bundle_id"])
        if kind != "bundle" or (kind, key) in current:
            continue
        alias = missing.get(asset(row))
        if alias is not None and matches_verified_artifact(row, current["bundle", alias]):
            # Multiple verified keys may own different historical patch IDs.
            matches[alias] = key if alias not in matches else None
    return {alias: key for alias, key in matches.items() if key and alias not in protected}


def rekey_rediscovered_patches(records, previous, aliases):
    """Keep fresh patch data at its original extraction position, including gaps for helpers."""
    if not aliases:
        return {}
    moved = {}
    for (kind, key), patch in records.items():
        if kind != "patch" or patch["bundle_id"] not in aliases:
            continue
        owner, _, position = key.partition(":")
        if owner != patch["bundle_id"] or not position.isdecimal():
            raise ValueError("Invalid rediscovered patch identity")
        moved[key] = f"{aliases[owner]}:{position}"
    if not moved:
        return moved

    path = ROOT / "database/ids.json"
    registry = merge_ids(json.loads(path.read_bytes()))
    reserved = registry["patch"]
    last = initial = max(reserved.values(), default=0)
    for alias, key in moved.items():
        patch = records.pop(("patch", alias))
        bundle = aliases[patch["bundle_id"]]
        prior = previous.get(("patch", key))
        if (
            ("patch", key) in records or reserved.get(alias) != patch["id"]
            or registry["bundle"].get(bundle) != records["bundle", bundle]["id"]
            or (prior is not None and (
                prior["bundle_id"] != bundle or prior["id"] != reserved.get(key)
            ))
        ):
            raise ValueError("Conflicting recovered patch identities")
        if key not in reserved:
            # Newly public positions need their own reservation, not the provisional key's ID.
            last += 1
            reserved[key] = last
        records["patch", key] = {
            **patch, "catalog_id": key, "legacy_id": reserved[key], "id": reserved[key],
            "bundle_id": bundle, "bundle_fk": records["bundle", bundle]["id"],
        }
    links = [
        key for (kind, key), row in records.items()
        if kind == "patch_package" and row["patch_id"] in moved
    ]
    for alias in links:
        row = records.pop(("patch_package", alias))
        patch = moved[row["patch_id"]]
        numeric = reserved[patch]
        key = f"{numeric}:{row['package_fk']}"
        if ("patch_package", key) in records:
            raise ValueError("Conflicting recovered patch relationships")
        records["patch_package", key] = {**row, "patch_id": patch, "patch_fk": numeric}
    if last != initial:
        from scripts.generate_database import encoded

        with TemporaryDirectory(dir=path.parent) as staging:
            temporary = Path(staging) / path.name
            temporary.write_bytes(encoded(registry))
            temporary.replace(path)
    return moved


def with_inventory(observed, verified):
    # Keep the latest attempt status, channel selection and publisher fields.
    fields = (
        "metadata_status", "patch_list_available", "patch_count", "packages", "file_hash",
        "patch_metadata_version", "patch_metadata_schema_version", "patcher_runtime",
        "patch_completeness_version", "extracted_patch_count", "reseam_bundle",
    )
    recovered = {**observed, **{key: verified[key] for key in fields if key in verified}}
    # The latest attempt can fail without invalidating a verified list for these bytes.
    recovered["need_patches_update"] = (
        recovered["metadata_status"] != "verified" and not recovered.get("extraction_terminal")
    )
    return recovered


def summarize_recovered(records, recovered, hidden_counts):
    # Legacy summaries included helpers. Count surviving rows without renumbering
    # their original positions or treating a helper-only extraction as empty.
    inventories = {key: [] for key in recovered}
    for (kind, _), patch in records.items():
        if kind == "patch" and patch["bundle_id"] in inventories:
            inventories[patch["bundle_id"]].append(patch)
    for key, patches in inventories.items():
        bundle = records["bundle", key]
        bundle["packages"] = sorted({p["name"] for patch in patches for p in patch["packages"]})
        if bundle["metadata_status"] == "verified":
            bundle["patch_count"] = len(patches)
            if hidden_counts[key]:
                bundle.setdefault("extracted_patch_count", len(patches) + hidden_counts[key])


def legacy_compatibility(row):
    # Pre-migration backups have only the SQL representation. An existing
    # relationship with no versions means unrestricted, not unsupported.
    packages = row["packages"]
    if not packages:
        return [] if row.get("universal") is False else None
    by_name = {item["name"]: item.get("versions") or None for item in packages}
    if len(by_name) == len(packages):
        return by_name
    return [{"name": item["name"], "versions": item.get("versions") or None} for item in packages]


def retired_record(row):
    return {**row, "is_latest": False, "availability": "unavailable", "channels": []}


def rollback_history(
    current, active, tip, configured, *, scans=None, skipped_patches=()
):
    """Reconcile the working record maps and return tip records requiring verification."""
    retained = {}

    def include(key):
        if key not in current and key not in active and key in tip:
            retained[key] = tip[key]

    releases = {
        key: row for (kind, key), row in tip.items()
        if kind == "history_release" and row["source_url"].lower() in configured
        and not row.get("draft") and not row.get("upcoming_release")
    }
    # A numbered release can take over an older tag-only key, even if both
    # keys were already published. Reconcile the whole source as discovery does.
    # Disabled sources and failed inventories contain restored rows, not a provider page.
    unchanged = {
        key.lower() for (kind, key), row in current.items()
        if kind == "history_source" and row.get("status") != "complete"
    }
    restored = {
        key: row for (kind, key), row in active.items()
        if kind == "history_release" and row.get("source_url")
    }
    # A previous attempt may have checkpointed a successful scan before this
    # one failed. Only skip rows inherited from the restored generation itself.
    pending = {
        key: row for (kind, key), row in current.items()
        if kind == "history_release" and row.get("source_url") and (
            row["source_url"].lower() not in unchanged or key not in restored
            or row["source_url"].lower() in (scans or {})
            or row.get("last_verified_at") != restored[key].get("last_verified_at")
            or row.get("upstream_id") != restored[key].get("upstream_id")
        )
    }
    unobserved = unchanged - (scans or {}).keys() - {
        row["source_url"].lower() for row in pending.values()
    }
    hints = inherited_tag_hints(releases, restored, unobserved)
    updates = rediscovered_releases(releases, pending, restored=restored, scans=scans)
    # An overwritten archive row never passed through catalog_records. Give it
    # the same candidate links before reconciliation filters reused tags.
    displaced = [row for row in updates.values() if row and "bundle_ids" not in row
                 and "source_id" in row and "version" in row]
    if displaced:
        by_release = {}
        for (kind, key), bundle in current.items():
            if kind == "bundle":
                tag = bundle["source_id"], bundle["version"]
                by_release.setdefault(tag, []).append(key)
        for row in displaced:
            row["bundle_ids"] = sorted(by_release.get((row["source_id"], row["version"]), []))
    # Two independently assigned keys can trade places. Vacate both before inserting.
    for key in updates.keys() & pending.keys():
        del current["history_release", key]
    for row in updates.values():
        if row is None:
            continue
        identity = ("history_release", row["id"])
        if identity in current:
            raise ValueError("Conflicting recovered release identities")
        # Replayed releases bypass the normal retention loop during publication.
        current[identity] = retired_record(row) if row.get("availability") == "unavailable" else row
        if identity in tip:
            retained[identity] = active.get(identity, tip[identity])
    for identifier, release in releases.items():
        key = ("history_release", identifier)
        # The same release may have been discovered before its first successful extraction.
        # Keep the restored metadata; publication merges these links into any fresher row.
        existing = active.get(key, current.get(key))
        if (key in active and existing.get("upstream_id") is None
                and release.get("upstream_id") is not None
                and pending.get(identifier, {}).get("upstream_id") != release["upstream_id"]):
            # Retention triggers verification of both stores. Import the ID,
            # not the publisher edits that the rollback deliberately removed.
            existing = retained[key] = {**existing, "upstream_id": release["upstream_id"]}
            if (release["source_url"].lower() in unchanged and key in current
                    and current[key].get("upstream_id") is None
                    and current[key].get("first_seen_at") == existing.get("first_seen_at")):
                current[key] = {**current[key], "upstream_id": release["upstream_id"]}
        if (identifier in hints and key in current
                and current[key].get("first_seen_at") == existing.get("first_seen_at")):
            # Even a tag-only correction must verify the physical tip before publication.
            existing = retained[key] = with_tag_lookup(existing, *hints[identifier])
            current[key] = with_tag_lookup(current[key], *hints[identifier])
        links = set(release.get("bundle_ids", []))
        if existing is None:
            retained[key] = (
                with_tag_lookup(release, *hints[identifier]) if identifier in hints else release
            )
        elif links.difference(
            existing.get("bundle_ids", []), current.get(key, {}).get("bundle_ids", [])
        ):
            # Links already supplied by either inventory must not block a damaged-tip replay.
            retained[key] = {
                **existing, "bundle_ids": sorted(links.union(existing.get("bundle_ids", [])))
            }
    # A tag rename removes release links, not the retired bundle or its inventory.
    sources = {
        key for (kind, key), row in tip.items()
        if kind == "source" and row["url"].lower() in configured
    }
    recovered = set()
    for key, bundle in tip.items():
        if key[0] != "bundle" or bundle.get("source_id") not in sources:
            continue
        restored = active.get(key)
        observed = current.get(key)
        if observed is not None:
            # Bundle IDs survive binary replacements. Match the fresh observation
            # first, preferring the restored inventory only for the same bytes.
            if not can_recover_inventory(bundle, observed):
                continue
            if restored is not None:
                if can_recover_inventory(restored, observed):
                    continue
                recovered.add(key[1])
            retained[key] = bundle
        elif restored is None:
            retained[key] = bundle
        elif can_recover_inventory(bundle, restored):
            retained[key] = with_inventory(restored, bundle)
            recovered.add(key[1])
    if not retained:
        return retained

    if recovered:
        # Replace the old inventory as a unit, including links whose patch IDs
        # survived the replacement. Only the in-memory working copy changes here.
        stale = {
            key for (kind, key), row in active.items()
            if kind == "patch" and row["bundle_id"] in recovered
        }
        stale.update(
            key for key in skipped_patches
            if ("patch", key) in current and current["patch", key]["bundle_id"] in recovered
        )
        links = [key for key, row in active.items()
                 if key[0] == "patch_package" and row["patch_id"] in stale]
        for key in stale:
            active.pop(("patch", key), None)
        for key in links:
            del active[key]

    for key, row in tip.items():
        if key[0] == "patch" and ("bundle", row["bundle_id"]) in retained:
            include(key)
    for key, row in tip.items():
        if key[0] == "patch_package" and ("patch", row["patch_id"]) in retained:
            include(key)
            package = ("package", str(row["package_fk"]))
            include(package)
            if package in tip:
                include(("app", tip[package]["name"]))
    return retained


class GenerationMismatch(ValueError):
    """A successful D1 read disagreed with the verified catalog snapshot."""


def _unique_record_fields(pairs):
    # A duplicate can make SQLite and the Python verifier read different document keys.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise GenerationMismatch("Duplicate key in D1 generation body")
    return fields


class Cloud:
    def __init__(self):
        import boto3
        from botocore.config import Config
        from botocore.exceptions import (
            ConnectionClosedError,
            ConnectTimeoutError,
            EndpointConnectionError,
            IncompleteReadError,
            ReadTimeoutError,
            ResponseStreamingError,
        )

        self.account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
        self.database = os.environ.get("CATALOG_D1_ID")
        self.status_probe = public_status
        self.bucket = os.environ.get("CATALOG_R2_BUCKET") or "patch-bundle-registry"
        self.http = httpx.Client(
            base_url="https://api.cloudflare.com/client/v4/accounts/" + self.account,
            headers={"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"]},
            timeout=60,
        )
        self.s3 = None
        self.s3_reads = None
        if os.environ.get("R2_ACCESS_KEY_ID"):
            options = {
                "endpoint_url": "https://" + self.account + ".r2.cloudflarestorage.com",
                "aws_access_key_id": os.environ["R2_ACCESS_KEY_ID"],
                "aws_secret_access_key": os.environ["R2_SECRET_ACCESS_KEY"],
                "region_name": "auto",
            }
            self.s3 = boto3.client(
                "s3",
                **options,
                config=Config(
                    retries={"max_attempts": 5, "mode": "standard"},
                    max_pool_connections=16,
                    connect_timeout=30,
                    read_timeout=60,
                ),
            )
            # Shared R2Reader policy must see failures before the SDK retries
            # them independently. Writes retain the normal SDK retry policy.
            self.s3_reads = boto3.client(
                "s3",
                **options,
                config=Config(
                    retries={"total_max_attempts": 1, "mode": "standard"},
                    max_pool_connections=4,
                    connect_timeout=30,
                    read_timeout=60,
                ),
            )
        self._r2_reader = R2Reader(
            self.read_object,
            workers=int(os.environ.get("CATALOG_R2_WORKERS") or "8"),
            transport_errors=(
                ConnectionClosedError,
                ConnectTimeoutError,
                EndpointConnectionError,
                IncompleteReadError,
                ReadTimeoutError,
                ResponseStreamingError,
            ),
        )

    def close(self):
        # run_operation closes on both success and failure. Only deadlines
        # need immediate persistence inside the transport retry loop.
        if hasattr(self, "_pressure"):
            try:
                self._pressure.save_pacing()
            except OSError:
                print("::warning::Could not save D1 pacing for the next step", flush=True)
        http = getattr(self, "http", None)
        if http is not None and hasattr(http, "close"):
            http.close()
        for attr in ("s3", "s3_reads"):
            client = getattr(self, attr, None)
            if client is not None and hasattr(client, "close"):
                client.close()

    def transfers(self):
        if not hasattr(self, "_transfers"):
            self._transfers = BlobCache(
                ROOT / "internal/r2-objects",
                self.get,
                self.put,
                workers=int(os.environ.get("CATALOG_R2_WORKERS") or "8"),
            )
        return self._transfers

    @contextmanager
    def phase(self, name):
        cache = self.transfers()
        before = dict(cache.metrics)
        progress = Progress(name)
        try:
            with progress:
                yield
        finally:
            result = {
                "phase": name,
                "status": progress.status,
                "elapsed_seconds": round(time.perf_counter() - progress.started, 3),
                "metrics": {
                    key: value - before.get(key, 0)
                    for key, value in cache.metrics.items()
                    if value != before.get(key, 0)
                },
            }
            if sys.platform == "linux":
                import resource

                result["peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            self.publication_metrics = getattr(self, "publication_metrics", {})
            self.publication_metrics.setdefault("publication_phases", []).append(result)
            print(json.dumps({"cloudflare_phase": result}), flush=True)

    def report(self, operation, started):
        cache = self.transfers()
        cache.trim(int(os.environ.get("CATALOG_OBJECT_CACHE_BYTES") or str(1024**3)))
        metrics = {
            "operation": operation,
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            **dict(cache.metrics),
            **getattr(self, "publication_metrics", {}),
            "r2_read_retries": getattr(getattr(self, "_r2_reader", None), "retries", 0),
        }
        path = ROOT / "internal/cache/cloudflare-performance.json"
        try:
            history = json.loads(path.read_bytes())
            if not isinstance(history, list):
                history = []
        except (OSError, ValueError):
            history = []
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encode([*history[-23:], metrics]))
        print(json.dumps({"cloudflare_performance": metrics}), flush=True)

    def pressure(self):
        if not hasattr(self, "_pressure"):
            self._pressure = WritePressure(getattr(self, "database", None))
        return self._pressure

    def api(self, method, path, *, retry_safe=False, **kwargs):
        safe = retry_safe or method.upper() in {"GET", "HEAD"}
        d1 = path.startswith("/d1/database/")
        metrics = getattr(self, "_transfers", None) if d1 else None
        probe_only = d1 and self.pressure().open_until is not None
        for attempt in range(D1_OVERLOAD_ATTEMPTS):
            started = time.monotonic()
            try:
                try:
                    response = self.http.request(method, path, **kwargs)
                finally:
                    if metrics is not None:
                        metrics.add("d1_attempt_ms", (time.monotonic() - started) * 1000)
                        metrics.add("d1_attempt_ms_samples")
            except httpx.TransportError as error:
                cause = error
                certificate_error = False
                while cause is not None:
                    certificate_error |= isinstance(cause, ssl.SSLError)
                    cause = cause.__cause__
                retryable = safe and attempt < 4 and not probe_only and not certificate_error
                if d1 and not certificate_error:
                    delay = self.pressure().retry_delay(attempt, 0, retryable)
                if not retryable:
                    raise RuntimeError(
                        "Cloudflare connection failed; verify any uncertain write before retrying"
                    ) from error
                if not d1:
                    delay = 2**attempt + random.uniform(0, 1)  # noqa: S311
                if metrics is not None:
                    metrics.add("d1_retry_wait_seconds", delay)
                time.sleep(delay)
                continue
            if response.status_code in (429, 500, 502, 503, 504):
                requested = retry_after(response.headers.get("Retry-After", ""))
                overloaded = d1 and is_d1_overloaded(response)
                attempts = D1_OVERLOAD_ATTEMPTS if overloaded else 5
                exhausted = probe_only or attempt + 1 >= attempts
                if d1:
                    pressure = self.pressure()
                    delay = pressure.retry_delay(
                        attempt, requested, safe and not exhausted, overloaded=overloaded
                    )
                details = error_details(response)
                if overloaded:
                    if hasattr(self, "_transfers"):
                        self._transfers.add("d1_overloads")
                    probe = getattr(self, "status_probe", None)
                    if probe is not None:
                        self.status_probe = None  # One anonymous check per publisher run.
                        status = diagnose_overload(probe)
                        print(json.dumps({"cloudflare_status": status}), flush=True)
                    if probe is not None or pressure.circuit_path is not None:
                        delay = max(0, pressure.open_until - time.monotonic())
                if not safe and (d1 or response.status_code != 429):
                    raise RuntimeError(
                        "Cloudflare write outcome is uncertain; verify before retrying" + details
                    )
                if exhausted:
                    break
                if requested > 60:
                    raise RuntimeError(
                        "Cloudflare requested a cooldown longer than 60 seconds; retry later"
                        + details
                    )
                if not d1:
                    delay = max(requested, 2**attempt + random.uniform(0, 1))  # noqa: S311
                print(json.dumps({"cloudflare_retry": {
                    "http_status": response.status_code, "attempt": attempt + 1,
                    "delay_seconds": round(delay, 3), "details": details,
                }}), flush=True)
                if metrics is not None:
                    metrics.add("d1_retry_wait_seconds", delay)
                time.sleep(delay)
                continue
            if not response.is_success:
                raise RuntimeError(
                    f"Cloudflare API failed with HTTP {response.status_code}"
                    + error_details(response)
                )
            result = response.json()
            if not result.get("success"):
                raise RuntimeError(
                    "Cloudflare API returned unsuccessful status" + error_details(response)
                )
            return result["result"]
        raise RuntimeError(
            f"Cloudflare API retries exhausted (HTTP {response.status_code})" + details
        )

    def sql(self, sql, params=()):
        if not self.database:
            raise RuntimeError("CATALOG_D1_ID is required for D1 queries")
        metrics = self.transfers()
        read = sql.lstrip().upper().startswith("SELECT ") and ";" not in sql
        pressure = self.pressure()
        with pressure.query(
            metrics, isinstance(sql, BulkWrite), verify=isinstance(sql, VerificationRead)
        ):
            metrics.add("d1_requests")
            result = self.api(
                "POST",
                f"/d1/database/{self.database}/query",
                retry_safe=read or isinstance(sql, ReplayableWrite),
                json={"sql": sql, "params": list(params)},
            )
            pressure.server_ms = record_metadata(metrics, result)
            if not all(row.get("success") for row in result):
                raise RuntimeError("D1 query failed" + query_error_details(result))
            return result[0].get("results", [])

    def replayable_write(self, statement, params=()):
        return self.sql(ReplayableWrite(statement), params)

    def bulk_write(self, statement, params):
        return self.sql(BulkWrite(statement), params)

    def cleanup_query(self, statement, params):
        # Keep one pause between cleanup requests, across scan pages, mutation
        # batches, and consecutive cleanup calls. Monotonic time ignores clock jumps.
        pressure = self.pressure()
        pressure.pace(getattr(self, "_transfers", None), D1_CLEANUP_INTERVAL_SECONDS)
        pressure.cleanup = True
        try:
            return self.sql(statement, params)
        finally:
            # Failed requests consume resources too. Keep pacing on resumption.
            pressure.cleanup = False
            pressure.last_finish = time.monotonic()

    def apply_cleanup_batch(self, statement, params, rowids):
        restricted = statement + " AND rowid IN (SELECT value FROM json_each(?))"  # noqa: S608
        if ";" not in statement and statement.startswith((
            "DELETE FROM catalog_records WHERE ", "UPDATE catalog_records SET to_seq=NULL WHERE ",
        )):
            restricted = ReplayableWrite(restricted)
        self.cleanup_query(
            restricted,
            [*params, encode(rowids).decode()],
        )
        self.transfers().add("d1_cleanup_batches")

    def apply_cleanup_page(self, operations, matches, progress, completed, scanned):
        groups = [[] for _ in operations]
        for rowid, action in matches:
            if action is not None:
                groups[action - 1].append(rowid)
        for (statement, params), targets in zip(operations, groups, strict=True):
            for start in range(0, len(targets), D1_CLEANUP_BATCH_SIZE):
                batch = targets[start : start + D1_CLEANUP_BATCH_SIZE]
                self.apply_cleanup_batch(statement, params, batch)
                completed += len(batch)
                progress.update(rows=completed, rows_scanned=scanned)
        progress.update(rows=completed, rows_scanned=scanned)
        return completed

    def cleanup_records(self, statement, params=()):
        self.cleanup_record_operations([(statement, params)])

    def cleanup_record_operations(self, operations, *, automatic_retention=False):
        # Classify a bounded rowid page once. The first matching operation wins:
        # a discarded future version must be deleted, never reopened.
        cases, bindings = [], []
        for action, (statement, params) in enumerate(operations, 1):
            predicate = statement.split(" WHERE ", 1)[1]
            cases.append(f"WHEN ({predicate}) THEN {action}")
            bindings.extend(params)
        # Only fixed internal predicates enter the projection. Sequence values stay bound.
        selection = f"SELECT rowid, CASE {' '.join(cases)} END AS action FROM catalog_records"  # noqa: S608
        cursor = None
        completed = scanned = 0
        with Progress("d1_cleanup") as progress:
            while True:
                rows = self.cleanup_query(
                    selection + (" WHERE rowid>?" if cursor is not None else "")
                    + " ORDER BY rowid LIMIT ?",
                    [*bindings, *([cursor] if cursor is not None else []), D1_CLEANUP_SCAN_SIZE],
                )
                # Once a version is gone, finish retiring its generation and objects.
                if automatic_retention and not completed and self.pressure().defer_retention:
                    return False
                if not rows:
                    return True
                scanned += len(rows)
                matches = ((row["rowid"], row["action"]) for row in rows)
                completed = self.apply_cleanup_page(
                    operations, matches, progress, completed, scanned
                )
                cursor = rows[-1]["rowid"]
                if len(rows) < D1_CLEANUP_SCAN_SIZE:
                    return True

    @staticmethod
    def put_category(key):
        if key.startswith("objects/"):
            return "object"
        if key.startswith("generations/"):
            return "purge_cursor" if key.endswith(".purge") else "generation_manifest"
        if key.startswith("checkpoints/objects/"):
            return "checkpoint_block"
        if key == "checkpoints/latest.json":
            return "checkpoint_manifest"
        if key == "receipts/latest-activation.json":
            return "receipt"
        return "other"

    def put(self, key, body):
        cache = self.transfers()
        expected = hashlib.md5(body, usedforsecurity=False).hexdigest()
        for attempt in range(5):
            try:
                response = self.s3.put_object(Bucket=self.bucket, Key=key, Body=body)
                break
            except Exception as error:
                response = getattr(error, "response", {})
                if not isinstance(response, dict):
                    response = {}
                code = response.get("Error", {}).get("Code")
                status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                transient = (
                    code in {
                        "SlowDown",
                        "ServiceUnavailable",
                        "InternalError",
                        "RequestTimeout",
                        "RequestTimeoutException",
                        "Conflict",
                        "TooManyRequests",
                        "BandwidthLimitExceeded",
                    }
                    or status in {408, 409, 429, 500, 502, 503, 504}
                )
                if not transient or attempt == 4:
                    raise
                time.sleep(2**attempt * 0.25)

        # Count acknowledged PUTs independently of subsequent integrity checks.
        cache.add("r2_puts")
        cache.add("r2_puts_" + self.put_category(key))
        # R2 returns the stored bytes' MD5 as a single-part ETag. A match
        # proves the upload without a billed read of the same object; any
        # other ETag leaves the object to the normal download verification.
        etag = str((response or {}).get("ETag", "")).strip('"').lower()
        return etag == expected

    def read_object(self, key):
        body = self.s3_reads.get_object(Bucket=self.bucket, Key=key)["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def get(self, key):
        return self._r2_reader.read(key)

    def blob(self, body, known):
        return self.transfers().upload(body, known)

    def active(self):
        rows = self.sql(
            "SELECT g.* FROM catalog_state s JOIN catalog_generations g ON g.seq=s.active_seq"
            " WHERE s.id=1 AND g.status='ready'"
        )
        return rows[0] if rows else None

    def document(self, generation):
        body = self.get(generation["manifest_key"])
        document = json.loads(body)
        if document["manifest"]["generation"] != generation["generation"]:
            raise ValueError("Generation manifest mismatch")
        return document

    def verified_blob(self, digest, fresh=False):
        return self.transfers().read(digest, fresh=fresh)

    @staticmethod
    def object_digests(document):
        return (
            set(document_files(document).values())
            | set(document["record_blocks"])
            | {document["ids"]}
            | ({document["reserved_ids"]} if "reserved_ids" in document else set())
            | ({document["refresh_inputs"]} if document.get("refresh_inputs") else set())
            | set(document.get("record_objects", []))
        )

    def checkpoint(self, *, cleanup_obsolete=True):
        from scripts.cloudflare_checkpoint import save

        save(self, ROOT, cleanup_obsolete=cleanup_obsolete)

    def restore_checkpoint(self):
        from scripts.cloudflare_checkpoint import restore

        restore(self, ROOT, merge_ids, clean_inputs)

    def download_catalog(self, document, refresh_inputs=False):
        files = document_files(document)
        manifest = document["manifest"]
        identifiers = json.loads(self.verified_blob(document["ids"]))
        tips = self.sql(
            "SELECT * FROM catalog_generations WHERE status='ready' ORDER BY seq DESC LIMIT 1"
        )
        if tips:
            # Rollback changes the public pointer, but newer records still own their IDs.
            tip = self.document(tips[0])
            identifiers = merge_ids(identifiers, json.loads(self.verified_blob(tip["ids"])))
            if "reserved_ids" in tip:
                identifiers = merge_ids(
                    identifiers, json.loads(self.verified_blob(tip["reserved_ids"]))
                )
        else:
            identifiers = merge_ids(identifiers)
        if refresh_inputs:
            newer = tips[0]["generation"] if tips else None
            self.download_refresh_inputs(document, identifiers, newer)
            return
        target = ROOT / "database" / manifest["snapshot"]
        target.mkdir(parents=True, exist_ok=True)
        self.transfers().prefetch(files.values())
        for name, digest in files.items():
            path = (target / name).resolve()
            if not path.is_relative_to(target.resolve()):
                raise ValueError("Unsafe snapshot path")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.verified_blob(digest))
        (ROOT / "database/manifest.json").write_bytes(encode(manifest))
        (ROOT / "database/ids.json").write_bytes(encode(identifiers))

    @staticmethod
    def history_archive(records):
        computed = {
            "bundle_ids",
            "runtimes",
            "bundle_types",
            "is_latest",
            "channels",
            "metadata_document_url",
            "document_key",
        }
        releases, sources = {}, {}
        for item in records:
            if item["kind"] == "history_release":
                releases[item["key"]] = {
                    key: value for key, value in item["data"].items() if key not in computed
                }
            elif item["kind"] == "history_source":
                sources[item["key"]] = item["data"]
        return {"releases": releases, "sources": sources}

    def refresh_archive(self, document, base, records):
        files = document_files(document)
        prefix = "database/" + document["manifest"]["snapshot"] + "/"
        entries = {
            prefix + name: (base / name).read_bytes()
            for name in REFRESH_FILES
            if name in files
        }
        entries["database/manifest.json"] = encode(document["manifest"])
        entries["database/ids.json"] = (ROOT / "database/ids.json").read_bytes()
        entries["internal/cache/history/archive.json"] = encode(self.history_archive(records))
        for name in REFRESH_ROOT_FILES:
            if (ROOT / name).is_file():
                entries[name] = (ROOT / name).read_bytes()
        supplemental = []
        body = pack_refresh(entries, document["manifest"]["generation"], supplemental=supplemental)
        if supplemental:
            document["refresh_supplemental"] = supplemental
            print("Restoring oversized refresh inputs from snapshot: " + ", ".join(supplemental))
        return body

    def refresh_entries(self, document):
        files = document_files(document)
        manifest = document["manifest"]
        if (
            not re.fullmatch(r"[a-f0-9]{24}", manifest["generation"])
            or manifest["snapshot"] != "snapshots/" + manifest["generation"]
        ):
            raise ValueError("Unsafe refresh snapshot path")
        prefix = "database/" + manifest["snapshot"] + "/"
        required = {prefix + name for name in REFRESH_FILES if name in files}
        required |= {
            "database/manifest.json",
            "database/ids.json",
            "internal/cache/history/archive.json",
        }
        entries = unpack_refresh(
            self.verified_blob(document["refresh_inputs"]),
            manifest["generation"],
            required | set(REFRESH_ROOT_FILES),
        )
        supplemental = {
            prefix + name for name in ("bundles.json", "packages.json") if name in files
        }
        external = document.get("refresh_supplemental", [])
        if not isinstance(external, list) or any(
            name not in REFRESH_FILES or name not in files or prefix + name in entries
            for name in external
        ):
            raise ValueError("Invalid supplemental refresh inputs")
        supplemental.update(prefix + name for name in external)
        if (
            not (required - supplemental) <= entries.keys()
            or json.loads(entries["database/manifest.json"]) != manifest
        ):
            raise ValueError("Refresh archive manifest mismatch")
        # Initial compact archives omitted indexes needed by metadata refresh.
        # Fetch only those missing indexes and verify them against the generation.
        for name in supplemental - entries.keys():
            entries[name] = self.verified_blob(files[name[len(prefix) :]])
            json.loads(entries[name])
        for name, body in entries.items():
            if (
                name.startswith(prefix)
                and hashlib.sha256(body).hexdigest() != files[name[len(prefix) :]]
            ):
                raise ValueError("Refresh archive snapshot integrity mismatch")
        if hashlib.sha256(entries["database/ids.json"]).hexdigest() != document["ids"]:
            raise ValueError("Refresh archive ID integrity mismatch")
        return entries

    def download_refresh_inputs(self, document, identifiers, tip_generation=None):
        files = document_files(document)
        manifest = document["manifest"]
        if (
            not re.fullmatch(r"[a-f0-9]{24}", manifest["generation"])
            or manifest["snapshot"] != "snapshots/" + manifest["generation"]
        ):
            raise ValueError("Unsafe refresh snapshot path")
        prefix = "database/" + manifest["snapshot"] + "/"
        if document.get("refresh_inputs"):
            entries = self.refresh_entries(document)
            print("Restoring compact generation-bound refresh inputs", flush=True)
        else:
            # Existing generations need no reseeding or republishing to use the fast path.
            names = [name for name in REFRESH_FILES if name in files]
            self.transfers().prefetch(files[name] for name in names)
            entries = {prefix + name: self.verified_blob(files[name]) for name in names}
            entries["database/manifest.json"] = encode(manifest)
            entries["internal/cache/history/archive.json"] = encode(
                self.history_archive(self.iter_records(document))
            )
            print(
                "Restoring legacy generation input subset; skipping generated API shards",
                flush=True,
            )
        if tip_generation and tip_generation != manifest["generation"]:
            # Private refresh inputs only. Generation backups are rebuilt from records.
            name = "internal/cache/history/archive.json"
            archive = json.loads(entries[name])
            archive["rollback"] = {
                "generations": [manifest["generation"], tip_generation], "scans": {},
            }
            entries[name] = encode(archive)
        # Validate every payload and ID merge before replacing any restored input.
        entries["database/ids.json"] = encode(identifiers)
        for body in entries.values():
            json.loads(body)
        for name, body in entries.items():
            target = (ROOT / name).resolve()
            if not target.is_relative_to(ROOT.resolve()):
                raise ValueError("Unsafe refresh input path")
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + ".restore-tmp")
            temporary.write_bytes(body)
            temporary.replace(target)

    def publication_records(self, document, *, current=None, skipped_patches=None):
        records, archived = {}, {}
        if not document:
            return records, archived
        skipped = set()
        for item in self.iter_records(document):
            kind, key, row = item["kind"], item["key"], item["data"]
            identity = (kind, key)
            if identity in records or identity in skipped:
                raise ValueError("Previous snapshot contains duplicate record identities")
            if kind == "patch" and "snapshot_compatibility" in item:
                archived[key] = item["snapshot_compatibility"]
            # Reconciliation retains missing rows, never replaces a fresh patch or link.
            # Only omit overlaps whose current owner already exists in this generation:
            # a provisional bundle can still be rekeyed. Unordered legacy blocks simply
            # keep more rows. The D1 diff reads the complete physical tip separately.
            if current is not None and kind in ("patch", "patch_package") and identity in current:
                fresh = current[identity]
                owner = fresh if kind == "patch" else current.get(("patch", fresh["patch_id"]))
                if owner and ("bundle", owner["bundle_id"]) in records and (
                    kind != "patch" or row["bundle_id"] == owner["bundle_id"]
                ):
                    skipped.add(identity)
                    if skipped_patches is not None and kind == "patch":
                        skipped_patches.add(key)
                    continue
            records[identity] = row
        return records, archived

    def diff_inputs(self, records, previous):
        # Replay verified, locally cached blocks one at a time. After rollback
        # or repair the physical tip can differ from the active snapshot.
        if previous:
            for item in self.iter_records(previous):
                identity = item["kind"], item["key"]
                yield *identity, records.pop(identity, None), item["data"]
        for kind, key in sorted(records):
            yield kind, key, records.pop((kind, key)), None

    def recovered_compatibility(self, document, bundle_ids):
        # D1 normalizes package restrictions for SQL. Recover the original JSON
        # from the verified generation, including repeated or empty restrictions.
        files = document_files(document)
        if "patch-bundle-index.json" in files:
            index = json.loads(self.verified_blob(files["patch-bundle-index.json"]))
        elif "patch-index.json" in files:
            index = json.loads(self.verified_blob(files["patch-index.json"]))["bundles"]
        else:
            return {}
        pages = {page for key in bundle_ids for page in index.get(key, [])}
        return {
            row["id"]: row.get("compatiblePackages")
            for page in sorted(pages) for row in json.loads(self.verified_blob(files[page]))
            if row["bundle_id"] in bundle_ids
        }

    def recovered_snapshot(
        self, base, manifest, records, recovered, compatibility, aliases, patch_aliases, scratch
    ):
        """Publish the same inventory in D1 and the derived public snapshot."""
        from scripts import generate_database as db

        def checked_bytes(name):
            metadata = manifest["files"].get(name)
            path = base / name
            if metadata is None or not path.is_file():
                raise ValueError("Local catalog integrity mismatch")
            body = path.read_bytes()
            if db.digest(body) != metadata["sha256"] or len(body) != metadata["bytes"]:
                raise ValueError("Local catalog integrity mismatch")
            return body

        def read(name):
            return json.loads(checked_bytes(name))

        # catalog_records also consumes optional files that the new snapshot replaces.
        # Checking the regenerated upload cannot detect damage to those original inputs.
        def check_optional(name):
            if name in manifest["files"] or (base / name).exists():
                checked_bytes(name)

        for name in ("apps.json", "packages.json", "package-records.json"):
            check_optional(name)

        sources = {row["id"]: row for row in read("sources.json")}
        if aliases:
            for source in sources.values():
                source["bundles"] = [aliases.get(key, key) for key in source["bundles"]]
        bundles = {}
        for bundle in read("bundles.json"):
            check_optional(f"bundles/{bundle['id']}.json")
            key = aliases.get(bundle["id"], bundle["id"])
            if key != bundle["id"]:
                bundle.update(id=key, legacy_id=records["bundle", key]["id"])
            bundles[key] = bundle
            bundle.pop("detail_file", None)
            if key in recovered:
                bundles[key] = with_inventory(bundle, records["bundle", key])
        rows = [
            row for name in manifest["files"] if name.startswith("patches/")
            for row in read(name) if row["bundle_id"] not in recovered
        ]
        for row in rows:
            if row["id"] in patch_aliases:
                key = patch_aliases[row["id"]]
                row.update(
                    id=key, legacy_id=records["patch", key]["id"],
                    bundle_id=aliases[row["bundle_id"]],
                )
        for (kind, key), row in records.items():
            if kind != "patch" or row["bundle_id"] not in recovered:
                continue
            patch = {k: v for k, v in row.items() if k not in ("catalog_id", "bundle_fk")}
            patch.update(
                id=key, legacy_id=row["id"], packages=[dict(item) for item in row["packages"]],
                compatiblePackages=compatibility[key] if key in compatibility
                else legacy_compatibility(row),
            )
            rows.append(patch)
        # An older manual label may have been removed or reduced to a partial override.
        # Keep prior provider data only when the current cache no longer covers a recovered app.
        apps = {
            key: row for (kind, key), row in records.items()
            if kind == "app" and row.get("metadata_source") != "manual"
        }
        apps.update(db.read_json(ROOT / "database/app-metadata.json", {}).get("apps", {}))
        recovery_memory("loaded_pages")
        files = db.public_indexes(
            db.read_json(ROOT / "config/site.json"), sources, bundles, rows,
            db.read_json(ROOT / "database/ids.json"),
            {"apps": apps, "overrides": db.read_json(ROOT / "config/apps.json", {})},
        )
        # Recovered D1 records came from an older generation. Copy the refreshed
        # labels, not the public-only relationship lists or raw compatibility JSON.
        for app in files["apps.json"]:
            identity = ("app", app["package_name"])
            records[identity] = {
                **records[identity],
                **{key: app[key] for key in ("app_name", "icon_url", "metadata_source")},
            }
        for package in files["package-records.json"]:
            identity = ("package", str(package["id"]))
            if identity in records:
                records[identity] = {**records[identity], **package}
        for patch in rows:
            if patch["bundle_id"] in recovered:
                identity = ("patch", patch["id"])
                records[identity] = {
                    **records[identity], "packages": patch["packages"],
                    "compatiblePackages": patch["packages"],
                }
                if "options" in patch:
                    records[identity]["options"] = patch["options"]
        for name in ("releases.json", "availability.json", "refresh-jobs.json"):
            if name in manifest["files"]:
                files[name] = read(name)
            elif name == "refresh-jobs.json" and (base / name).exists():
                raise ValueError("Local catalog integrity mismatch")
        # Keep the exact public comparison for notifications on compact restores.
        # It is not an extraction proof and must not populate the private patch list.
        from scripts.notify_catalog_update import notification_inventory

        notification_inventories = {}
        comparison_bundles = {
            key: [] for key in recovered if records["bundle", key]["metadata_status"] == "verified"
        }
        for patch in rows:
            if patch["bundle_id"] in comparison_bundles:
                comparison_bundles[patch["bundle_id"]].append(patch)
        patch = None
        for key, patches in comparison_bundles.items():
            notification_inventories[key] = notification_inventory(patches)
        patches = None
        del comparison_bundles, patches
        count = len(rows)
        del rows
        hashes = {name: row["sha256"] for name, row in manifest["files"].items()}
        history = base / "history.json"

        def snapshot_items():
            recovery_memory("writing_indexes")
            for name in list(files):
                yield name, files.pop(name)
            if not aliases and not notification_inventories:
                yield "history.json", history
                return
            recovery_memory("before_history")
            # Verify the original input, but keep the corrected identity on the next
            # compact refresh. The failed extraction itself must remain unverified.
            body = history.read_bytes()
            hashes["history.json"] = db.digest(body)
            private = json.loads(body)
            del body
            for alias, key in aliases.items():
                if key in private:
                    raise ValueError("Conflicting recovered bundle identities")
                private[key] = private.pop(alias)
                private[key]["bundle"].update(id=key, legacy_id=records["bundle", key]["id"])
            for key, inventory in notification_inventories.items():
                private[key]["notification_inventory"] = inventory
            entries = dict(sorted(private.items()))
            del private
            recovery_memory("writing_history")
            yield "history.json", entries

        generation, metadata = db.write_snapshot_items(scratch, snapshot_items())
        snapshot = "snapshots/" + generation
        if "history.json" not in hashes:
            with (scratch / snapshot / "history.json").open("rb") as stream:
                hashes["history.json"] = hashlib.file_digest(stream, "sha256").hexdigest()
        if db.digest(db.encoded(hashes))[:24] != manifest["generation"]:
            raise ValueError("Snapshot base integrity mismatch")
        return {
            **manifest, "snapshot": snapshot, "generation": generation, "files": metadata,
            "counts": {**manifest["counts"], "patches": count},
        }

    def publish(self, require_complete=True, *, notification_output=None, handoff=None):
        if (handoff is not None and notification_output is not None
                and handoff.resolve() == notification_output.resolve()):
            raise ValueError("Publication handoff and notification output must be different paths")
        self.publication_metrics = {}
        self.transfers().confirmed.clear()
        self.transfers().probe_digests.clear()
        with self.phase("publish"), TemporaryDirectory() as scratch:
            return self._publish(require_complete, Path(scratch), notification_output, handoff)

    def _publish(self, require_complete, scratch, notification_output, handoff):
        archive_name = "internal/cache/history/archive.json"
        archive_path = ROOT / archive_name

        def archive_revision():
            try:
                stat = archive_path.stat()
            except FileNotFoundError:
                return None
            return stat.st_ino, stat.st_mtime_ns, stat.st_size

        with self.phase("prepare_records"):
            clean_inputs(ROOT)
            original_archive = archive_revision()
            manifest, records = catalog_records(ROOT)
            configured, _ = configured_sources(ROOT)
            inventory_complete = True
            snapshot_sources = json.loads(
                (ROOT / "database" / manifest["snapshot"] / "sources.json").read_bytes()
            )
            if any(row["url"].lower() not in configured for row in snapshot_sources):
                raise ValueError("Catalog contains removed sources; rebuild before publication")
            snapshot_root = ROOT / "database" / manifest["snapshot"]
            if require_complete:
                inventory = source_channels(
                    json.loads((ROOT / "config/sources.json").read_text(encoding="utf-8")), ROOT
                )
                required = {
                    normalize_source(row["patches"], ROOT).lower() for row in inventory.values()
                } - disabled_sources(inventory, ROOT).keys()
                states = {
                    key.lower(): row
                    for (kind, key), row in records.items()
                    if kind == "history_source"
                }
                issue_sources = {
                    normalize_source(row["source"], ROOT).lower()
                    for row in read_issues(ROOT)
                    if row["phase"] == "Release check"
                    and row.get("observed_at", "")
                    >= states.get(normalize_source(row["source"], ROOT).lower(), {}).get(
                        "checked_at", "~"
                    )
                }
                inventory_complete = all(
                    states.get(url, {}).get("status") == "complete" for url in required
                )
                if any(
                    not states.get(url, {}).get("configured")
                    or not states[url].get("required", True)
                    or (
                        states[url].get("status") != "complete"
                        and not (states[url].get("status") == "incomplete" and url in issue_sources)
                    )
                    for url in required
                ):
                    raise ValueError("Historical reconciliation incomplete; publication refused")
                del inventory, required, states, issue_sources
            del snapshot_sources
        with self.phase("read_previous_generation"):
            active = self.active()
            if active and not require_complete:
                raise ValueError(
                    "Seed is only allowed for an empty catalog; use normal publication"
                )
            active_document = self.document(active) if active else None
            if active_document and source_purge_pending(active_document):
                # A prior purge may have discarded generation rows before removing
                # their record versions. Finish it before choosing or reusing a seq.
                try:
                    self.finish_source_purge(active_document)
                except Exception as error:
                    generation = active["generation"]
                    self.publication_metrics["pending_source_purge_generation"] = generation
                    error.add_note(f"Active catalog {generation} still has pending source cleanup.")
                    raise
            # A pending purge can remove generations. Read their metadata after it;
            # the workflow's single-writer lock holds through staging and activation.
            generations = self.sql(
                "SELECT seq,generation,manifest_key,status FROM catalog_generations"
                " ORDER BY seq DESC"
            )
            ready = [row for row in generations if row["status"] == "ready"]
            tip = ready[0] if ready else None
            # A fresh runner may have lost the local cache after a failed insert.
            # Staging is a hint only: compare remote bytes before skipping each PUT.
            staged_manifest = None
            if generations and generations[0]["status"] == "staging":
                staging = generations[0]
                if staging["manifest_key"] == "generations/" + staging["generation"] + ".json":
                    try:
                        body = self.get(staging["manifest_key"])
                        self.transfers().probe_digests.update(self.object_digests(json.loads(body)))
                        staged_manifest = (staging["manifest_key"], body)
                    except Exception:
                        # An unreadable or incomplete manifest is replaced on retry.
                        self.transfers().add("staging_probe_failures")
            previous = (
                active_document
                if tip and active and tip["seq"] == active["seq"]
                else self.document(tip) if tip else None
            )
            had_pending_purge = previous is not None and source_purge_pending(previous)
            if previous and "reserved_ids" in previous:
                # A direct publish can bypass the normal download after a failed repair.
                local_ids = json.loads((ROOT / "database/ids.json").read_bytes())
                reserved = json.loads(self.verified_blob(previous["reserved_ids"]))
                if merge_ids(reserved, local_ids) != local_ids:
                    raise ValueError("Missing published ID reservations; download first")
                del local_ids, reserved
            # A rollback can leave a damaged physical tip. Only skip uploads and checks
            # for the active generation or objects independently verified in this run.
            trusted = self.object_digests(active_document) if active_document else set()
            skipped_active_patches = set() if previous is not active_document else None
            previous_data, archived = self.publication_records(
                active_document, current=records, skipped_patches=skipped_active_patches
            )
            tip_bundles = set()
            physical_data = previous_data
            after_rollback = bool(active_document and previous is not active_document)
            if previous is not active_document:
                physical_data, tip_archived = self.publication_records(previous, current=records)
                if active_document:
                    rollback = {}
                    if archive_path.exists():
                        rollback = json.loads(archive_path.read_bytes()).get("rollback", {})
                    lineage = [active["generation"], tip["generation"]]
                    scans = None
                    if rollback.get("generations") == lineage:
                        scans = rollback["scans"]
                    history = rollback_history(
                        records, previous_data, physical_data, configured, scans=scans,
                        skipped_patches=skipped_active_patches,
                    )
                    if history:
                        # A rollback may have followed a damaged publication. Check both stores
                        # before carrying any tip-only history into a different generation.
                        self.verify_document(previous)
                        self.verify_database(tip["seq"], previous)
                        trusted.update(self.object_digests(previous))
                        tip_bundles = {key for kind, key in history if kind == "bundle"}
                        for kind, key in history:
                            if kind == "patch":
                                archived.pop(key, None)
                                if key in tip_archived:
                                    archived[key] = tip_archived[key]
                        previous_data.update(history)
                    del history
                del tip_archived
            del skipped_active_patches
        with self.phase("reconcile_records"):
            removed = {
                (row.get("url") or row.get("source_url") or key).lower()
                for source_map in (previous_data, physical_data)
                for (kind, key), row in source_map.items()
                if kind in ("source", "history_source")
            } - configured
            aliases = missing_bundle_aliases(records, previous_data)
            for alias, key in aliases.items():
                observed = records.pop(("bundle", alias))
                numeric = previous_data["bundle", key]["id"]
                records["bundle", key] = {
                    **observed, "catalog_id": key, "legacy_id": numeric, "id": numeric,
                    "detail_file": f"bundles/{key}.json",
                }
            patch_aliases = rekey_rediscovered_patches(records, previous_data, aliases)
            indexed_patches = public_patch_rows(records, snapshot=True)
            # A newly verified JVM inventory is authoritative for the same bundle ID.
            # Historical retention must not resurrect exports now classified as helpers.
            verified_inventories = {
                key
                for (kind, key), row in records.items()
                if kind == "bundle" and row.get("metadata_status") == "verified"
            }
            replacements = {
                key for (kind, key), bundle in records.items()
                if kind == "bundle" and (kind, key) in previous_data
                and bundle_artifact_changed(previous_data[kind, key], bundle)
            }
            public_inventories = replacements | verified_inventories.intersection(aliases.values())
            for key in verified_inventories:
                bundle = records["bundle", key]
                completeness = bundle.get("patch_completeness_version", 0)
                if (
                    "extracted_patch_count" in bundle or completeness >= 4
                    or (bundle.get("patch_count") == 0 and completeness >= 2)
                    or (bundle.get("bundle_type") == "Reseam" and completeness >= 1)
                ):
                    public_inventories.add(key)
            replace_associations = verified_inventories | replacements
            superseded_patches, superseded_associations = set(), set()
            for key, row in previous_data.items():
                if key in records:
                    continue
                if key[0] == "patch" and (
                    row["bundle_id"] in public_inventories or is_internal_patch(row)
                    or (
                        row["bundle_id"] in verified_inventories
                        and row.get("metadata_status") in ("stale", "unverified", "missing")
                    )
                ):
                    superseded_patches.add(key[1])
                elif key[0] == "patch_package":
                    patch = records.get(("patch", row["patch_id"]))
                    if patch is not None and patch["bundle_id"] in replace_associations:
                        superseded_associations.add(key[1])
            patch = None  # Do not hold the last matching patch across the rebuild.
            # Retain upstream release deletions for configured (including disabled) sources.
            # Removing the source itself is an explicit purge.
            for key, row in previous_data.items():
                if key in records or key[0] == "refresh_jobs":
                    continue
                if key[0] == "patch" and (key[1] in superseded_patches or is_internal_patch(row)):
                    continue
                # Keep the new verified links, while retaining relationships for
                # fallback patches and releases absent from the current snapshot.
                if key[0] == "patch_package" and (
                    row["patch_id"] in superseded_patches or key[1] in superseded_associations
                ):
                    continue
                if key[0] == "source":
                    row = {**row, "enabled": False, "configured": False}
                elif key[0] == "history_source":
                    row = {**row, "configured": False, "status": "removed"}
                elif key[0] in ("bundle", "history_release"):
                    row = retired_record(row)
                else:
                    row = dict(row)
                records[key] = row
            recovered = set()
            for key, row in previous_data.items():
                if key not in records:
                    continue
                if key[0] == "history_release":
                    records[key]["bundle_ids"] = sorted(
                        set(records[key].get("bundle_ids", [])) | set(row.get("bundle_ids", []))
                    )
                elif key[0] == "bundle" and can_recover_inventory(row, records[key]):
                    # Compact inputs may lack a previously recovered list. Restore the
                    # summary after pruning so it never supersedes its own patch rows.
                    records[key] = with_inventory(records[key], row)
                    recovered.add(key[1])
            if aliases:
                for (kind, _), row in records.items():
                    if kind == "history_release":
                        row["bundle_ids"] = sorted({
                            aliases.get(key, key) for key in row.get("bundle_ids", [])
                        })
            records = reconcile_retained_records(records)
            records = filter_records(ROOT, records)
            recovered = {key for key in recovered if ("bundle", key) in records}
            if recovered:
                hidden_counts = Counter(
                    previous_data["patch", key]["bundle_id"] for key in superseded_patches
                    if is_internal_patch(previous_data["patch", key])
                )
                summarize_recovered(records, recovered, hidden_counts)
            for key, row in records.items():
                if key[0] == "bundle":
                    old = previous_data.get(key)
                    if old is not None and {
                        k: v for k, v in old.items() if k != "patch_refresh_attempted_at"
                    } == {
                        k: v for k, v in row.items() if k != "patch_refresh_attempted_at"
                    }:
                        if "patch_refresh_attempted_at" in old:
                            row["patch_refresh_attempted_at"] = old["patch_refresh_attempted_at"]
                        else:
                            row.pop("patch_refresh_attempted_at", None)
        # Retiring a bundle drops its public patch shards. Carry their original
        # restrictions with the immutable R2 backups, outside the normalized D1 data.
        retired = {
            key for (kind, key), row in records.items() if kind == "bundle"
            and row.get("availability") == "unavailable"
            and row.get("metadata_status") == "verified"
        }
        newly_retired = {
            key for key in retired
            if previous_data.get(("bundle", key), {}).get("availability") != "unavailable"
        }
        needed = recovered | newly_retired
        for document, keys in ((previous, needed & tip_bundles),
                               (active_document, needed - tip_bundles)):
            if document and keys:
                archived.update(self.recovered_compatibility(document, keys))
        row = old = None
        del previous_data, physical_data
        # Recovery only relabels packages and normalizes options on the recovered
        # patches. Neither changes visibility or the comparison of untouched rows.
        indexes_aligned = indexes_match(indexed_patches, records, recovered)
        del indexed_patches
        if recovered or aliases:
            with self.phase("index_recovered_inventory"), parked_inventory(
                records, recovered, patch_aliases, scratch
            ) as working:
                manifest = self.recovered_snapshot(
                    snapshot_root, manifest, working, recovered, archived, aliases, patch_aliases,
                    scratch,
                )
                snapshot_root = scratch / manifest["snapshot"]
            del working
        base_generation = manifest["generation"]

        def finish(document, *, activated_tip=False):
            # A fresh scan can precede the next download or the purge checkpoint.
            # It must start with the published owners, not provisional rollback keys.
            if (activated_tip and after_rollback and original_archive
                    and document.get("refresh_inputs")):
                try:
                    archive = self.refresh_entries(document)[archive_name]
                    if archive_revision() == original_archive:
                        atomic_write(archive_path, archive)
                except Exception as error:
                    # Activation already committed. Still report it and run retention.
                    print(f"Could not refresh local history after activation: {error}", flush=True)
            try:
                if handoff is None:
                    self.finish_publication(document)
                else:
                    self.record_activation(document, handoff)
            finally:
                # Activation precedes retention. Even a cleanup failure must report
                # the activated snapshot, not the local, pre-reconciliation build.
                if notification_output is not None:
                    try:
                        from scripts.notify_catalog_update import capture_snapshot

                        notification_output.write_bytes(encode(capture_snapshot(snapshot_root)))
                    except Exception as error:
                        print(f"Could not capture published catalog for notifications: {error}")

        with self.phase("upload_record_blocks"):
            known = trusted.copy()
            record_blocks = self.upload_records(records, known, retired=retired, archived=archived)
            del archived
            record_digest = hashlib.sha256(encode(record_blocks)).hexdigest()
            identity_digest = hashlib.sha256((ROOT / "database/ids.json").read_bytes()).hexdigest()
            generation = hashlib.sha256(
                encode([manifest["generation"], record_digest, identity_digest])
            ).hexdigest()[:24]
        source_purge_needed = (
            bool(removed)
            or (ROOT / "internal/cache/source-removals.json").exists()
            or had_pending_purge
        )
        if active and active["generation"] == generation:
            del records
            if source_purge_needed and not source_purge_pending(active_document):
                active_document["source_purge_pending"] = True
                self.put(active["manifest_key"], encode(active_document))
            finish(active_document)
            print("Catalog unchanged; no D1 writes or repeated full verification")
            return
        max_known_seq = generations[0]["seq"] if generations else 0
        existing = next((row for row in ready if row["generation"] == generation), None)
        repairing = False
        if existing:
            del records
            with self.phase("verify_existing_generation"):
                document = self.document(existing)
                existing_pending = source_purge_pending(document)
                self.verify_document(document)
                try:
                    self.verify_database(existing["seq"], document)
                except GenerationMismatch:
                    # A previously interrupted retention prune or damaged tip may
                    # leave this non-active generation incomplete in D1. Roll back
                    # tip mutations if needed, drop the generation row, and publish
                    # into a fresh monotonically increasing sequence.
                    repairing = True
                    was_tip = bool(tip and existing["seq"] == tip["seq"])
                    # A replay inherits unchanged rows from the physical predecessor.
                    # Refuse to discard a generation if that base is already damaged.
                    base = next((row for row in ready if row["seq"] != existing["seq"]), None)
                    base_doc = None
                    if base:
                        base_doc = (
                            active_document
                            if active and base["seq"] == active["seq"]
                            else self.document(base)
                        )
                        self.verify_database(base["seq"], base_doc)
                    if was_tip:
                        if not base:
                            raise
                        base_pending = source_purge_pending(base_doc)
                        self.reserve_tip_ids(base, base_doc, document)
                        # An interrupted cleanup must be recovered as staging, never
                        # used as the physical base of a different publication.
                        self.replayable_write(
                            "UPDATE catalog_generations SET status='staging' WHERE seq=?",
                            [existing["seq"]],
                        )
                        self.rewind_records(base["seq"] if base else 0)
                    self.replayable_write(
                        "DELETE FROM catalog_generations WHERE seq=?", [existing["seq"]]
                    )
                    generations = [row for row in generations if row["seq"] != existing["seq"]]
                    ready = [row for row in ready if row["seq"] != existing["seq"]]
                    tip = ready[0] if ready else None
                    if was_tip:
                        tip_doc = base_doc
                        previous = tip_doc
                        had_pending_purge = had_pending_purge or existing_pending or base_pending
                    records = {
                        (item["kind"], item["key"]): item["data"]
                        for item in self.iter_records(document)
                    }
                    existing = None
            if existing:
                if source_purge_needed and not existing_pending:
                    document["source_purge_pending"] = True
                    self.put(existing["manifest_key"], encode(document))
                with self.phase("activate_generation"):
                    self.replayable_write(
                        "UPDATE catalog_state SET active_seq=? WHERE id=1", [existing["seq"]]
                    )
                finish(document, activated_tip=existing["seq"] == tip["seq"])
                print("Reactivated verified existing generation")
                return
        with self.phase("recover_staging"):
            seq = max(max_known_seq, generations[0]["seq"] if generations else 0) + 1
            pending = [row for row in generations if row["status"] == "staging"]
            if pending and tip:
                # A repair interrupted after demotion can leave records or closing
                # boundaries from pruned generations before the first staging row.
                start = tip["seq"]
                end = min(row["seq"] for row in pending)
                if end > start + 1 and self.sql(
                    "SELECT 1 FROM catalog_records WHERE (from_seq>? AND from_seq<?) "
                    "OR (to_seq>? AND to_seq<?) LIMIT 1", [start, end, start, end],
                ):
                    self.rewind_records(start)
            # A retry of the same immutable generation can keep completed D1 batches.
            # Never reuse a sequence behind a ready generation (including after rollback).
            resume = next(
                (
                    row for row in pending
                    if row["generation"] == generation
                    and (not tip or row["seq"] > tip["seq"])
                ),
                None,
            )
            if resume:
                seq = resume["seq"]
            for row in pending:
                if resume and row["seq"] == seq:
                    continue
                abandoned = row["seq"]
                self.cleanup_record_operations([
                    ("DELETE FROM catalog_records WHERE from_seq=?", [abandoned]),
                    ("UPDATE catalog_records SET to_seq=NULL WHERE to_seq=?", [abandoned]),
                ])
                self.replayable_write("DELETE FROM catalog_generations WHERE seq=?", [abandoned])
        # Keep only the archive rows after the diff consumes the new records.
        history_records = [
            {"kind": kind, "key": key, "data": row}
            for (kind, key), row in records.items()
            if kind in ("history_release", "history_source")
        ]
        with self.phase("diff_d1_records"):
            pending_rows = []
            record_objects = set()
            expired = []
            record_count = len(records)
            writes = 0
            changed_kinds, metadata_only = Counter(), Counter()
            volatile = {
                "checked_at",
                "verified_at",
                "last_verified_at",
                "patch_refresh_attempted_at",
            }

            for kind, key, row, old in self.diff_inputs(records, previous):
                if row is None:
                    expired.append((kind, key))
                    continue
                prepared = self._prepare_row(
                    kind, row, known, old=old, record_objects=record_objects,
                )
                if prepared is None:
                    continue
                pending_rows.append((kind, key, seq, *prepared))
                writes += 1
                changed_kinds[kind] += 1
                if old is not None and {k: v for k, v in old.items() if k not in volatile} == {
                    k: v for k, v in row.items() if k not in volatile
                }:
                    metadata_only[kind] += 1

            pending_rows.sort(key=lambda row: (row[0], row[1]))
            expired.sort()
            del records
        names = set(manifest["files"]) | {"history.json"}
        paths = {name: snapshot_root / name for name in sorted(names)}
        with self.phase("upload_snapshot"):
            files = self.transfers().upload_files(paths, known, expected=manifest["files"])
        with self.phase("upload_generation_manifest"):
            manifest = {**manifest, "generation": generation, "snapshot": "snapshots/" + generation}
            manifest.pop("snapshot_ref", None)
            document = {
                "manifest": manifest,
                "base_generation": base_generation,
                "patch_indexes_aligned": indexes_aligned,
                "identity_digest": identity_digest,
                **compact_file_index(files, manifest),
                "record_blocks": record_blocks,
                "record_block_encoding": "gzip",
                "record_objects": sorted(record_objects),
                "ids": self.blob((ROOT / "database/ids.json").read_bytes(), known),
                "complete": require_complete and inventory_complete,
                "source_purge_pending": bool(removed)
                or (ROOT / "internal/cache/source-removals.json").exists()
                or had_pending_purge,
                "record_count": record_count,
            }
            document["refresh_inputs"] = self.blob(
                self.refresh_archive(document, snapshot_root, history_records), known
            )
            del history_records
        # Verify immutable objects before staging any records. A rejected archive
        # must not cause another full round of D1 inserts and cleanup on retry.
        with self.phase("verify_new_objects"):
            confirmed = trusted | self.transfers().confirmed if active_document else set()
            self.verify_document(document, skip_digests=confirmed)
        with self.phase("stage_generation"):
            manifest_key = "generations/" + generation + ".json"
            manifest_body = encode(document)
            if not resume or staged_manifest != (manifest_key, manifest_body):
                self.put(manifest_key, manifest_body)
            self.replayable_write(
                "INSERT INTO catalog_generations(seq,generation,manifest_key,status)"
                " VALUES(?,?,?,'staging') ON CONFLICT DO NOTHING",
                [seq, generation, manifest_key],
            )
        # JSON input uses one binding; each inserted row still runs the version-closing trigger.
        with self.phase("insert_d1_records"):
            if resume:
                self.insert_rows(pending_rows, repair=True)
            else:
                self.insert_rows(pending_rows)
        self.publication_metrics.update(
            {
                "changed_records_by_kind": dict(changed_kinds),
                "timestamp_only_changes_by_kind": dict(metadata_only),
            }
        )
        print(json.dumps(self.publication_metrics), flush=True)
        with self.phase("expire_and_count_d1_records"):
            self.expire_rows(seq, expired)
            count_sql = (
                "SELECT COUNT(*) AS n,COALESCE(SUM(from_seq=?),0) AS staged"
                " FROM catalog_records WHERE from_seq<=?"
                " AND (to_seq IS NULL OR to_seq>?)"
            )
            counts = self.sql(count_sql, [seq, seq, seq])[0]
            if counts["n"] != record_count or counts["staged"] != len(pending_rows):
                if not resume:
                    raise ValueError("D1 staged row count mismatch")
                # Conditional upserts already compare every intended staged body
                # and hash. Extra rows or damaged visibility boundaries require
                # the original discard-and-replay recovery path.
                self.cleanup_records("DELETE FROM catalog_records WHERE from_seq=?", [seq])
                self.cleanup_records(
                    "UPDATE catalog_records SET to_seq=NULL WHERE to_seq=?", [seq]
                )
                self.insert_rows(pending_rows)
                self.expire_rows(seq, expired)
                counts = self.sql(count_sql, [seq, seq, seq])[0]
                if counts["n"] != record_count or counts["staged"] != len(pending_rows):
                    raise ValueError("D1 staged row count mismatch")
            count = counts["n"]
            del pending_rows, expired
        if repairing or resume or previous is not active_document:
            with self.phase("verify_staged_records"):
                # After rollback, unchanged records come from the physical tip, not
                # the active snapshot. Verify those inherited versions before activation.
                self.verify_database(seq, document)
        # Atomic activation. The workflow concurrency group is the single-writer lock.
        with self.phase("activate_generation"):
            self.replayable_write(
                "UPDATE catalog_generations SET status='ready' WHERE seq=?", [seq]
            )
            self.replayable_write("UPDATE catalog_state SET active_seq=? WHERE id=1", [seq])
        finish(document, activated_tip=True)
        print(json.dumps({"generation": generation, "records_changed": writes, "records": count}))

    def resume_purge(self):
        # Complete interrupted removal before loading the next full record map.
        active = self.active()
        if not active:
            return
        document = self.document(active)
        if source_purge_pending(document):
            try:
                self.verify_document(document, metadata_only=True)
                self.finish_source_purge(document)
            except Exception:
                self.publication_metrics = {"pending_source_purge_generation": active["generation"]}
                raise

    @staticmethod
    def step_output(name):
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            try:
                with open(github_output, "a", encoding="utf-8") as output:
                    output.write(f"{name}=true\n")
            except OSError as error:
                print("Could not record publication step output: " + str(error), flush=True)

    def record_activation(self, document, handoff=None):
        generation = document["manifest"]["generation"]
        self.step_output("activated")
        self.publication_metrics = getattr(self, "publication_metrics", {})
        outcome = {"generation": generation, "published": True, "retention": "pending"}
        self.publication_metrics["publication_outcome"] = outcome
        print(json.dumps({"cloudflare_publication": outcome}), flush=True)
        if handoff is None:
            return
        if document.get("source_purge_pending") is True:
            outcome["source_purge"] = "pending"
        receipt = {
            **outcome,
            "run_id": os.getenv("GITHUB_RUN_ID"),
            "attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
            "recorded_at": int(time.time()),
            "manifest_sha256": hashlib.sha256(encode(document)).hexdigest(),
        }
        # A single bounded audit record, never an authority for destructive work.
        key = "receipts/latest-activation.json"
        body = encode(receipt)
        try:
            if not self.put(key, body) and self.get(key) != body:
                raise ValueError("Receipt mismatch")
        except Exception:
            # A receipt outage must not block mandatory removal after activation.
            print("::warning::Could not verify the R2 activation receipt", flush=True)
            self.transfers().add("activation_receipt_failures")
        pressure = self.pressure()
        try:
            atomic_write(handoff, encode({
                **receipt,
                "interval": pressure.retry_floor,
                "pacing": pressure.pacing_snapshot(),
                "defer": pressure.defer_retention,
                "open_until": pressure.open_until,
                "congested": pressure.congested,
            }))
        except Exception:
            # The fresh process cannot start without its handoff. Only finish
            # removal already committed by this activation, never retention.
            if document.get("source_purge_pending") is True:
                with self.phase("purge_removed_sources"):
                    self.finish_source_purge(document)
                outcome.pop("source_purge", None)
            raise
        if outcome.get("source_purge") == "pending":
            outcome["source_purge"] = "pending_at_activation"

    def maintain(self, handoff):
        receipt = json.loads(handoff.read_bytes())
        # close() persists pacing even on failure. Reject foreign state first.
        if (not isinstance(receipt, dict) or receipt.get("published") is not True
                or receipt.get("run_id") != os.getenv("GITHUB_RUN_ID")
                or receipt.get("attempt") != os.getenv("GITHUB_RUN_ATTEMPT")):
            raise ValueError("Stale publication handoff")
        # Both steps run on the same host. Keep the outstanding cooldown and
        # one-shot probe across the process boundary, including the first SELECT.
        pressure = self.pressure()
        if receipt["open_until"] is not None:
            pressure.open_until = max(pressure.open_until or 0, receipt["open_until"])
            pressure.pause_pending = True
        pressure.restore_handoff(receipt)
        active = self.active()
        if not active or receipt.get("generation") != active["generation"]:
            raise ValueError("Stale publication handoff")
        document = self.document(active)
        if hashlib.sha256(encode(document)).hexdigest() != receipt.get("manifest_sha256"):
            raise ValueError("Generation changed since publication handoff")
        self.verify_document(document, metadata_only=True)
        pressure.last_finish = time.monotonic()
        self.publication_metrics = {"publication_outcome": {
            "generation": active["generation"], "published": True, "retention": "pending",
        }}
        self.run_maintenance(document, defer=receipt["defer"], split=True)

    def finish_publication(self, document):
        self.record_activation(document)
        self.run_maintenance(document)

    def run_maintenance(self, document, *, defer=False, split=False):
        outcome = self.publication_metrics["publication_outcome"]
        generation = outcome["generation"]
        try:
            with self.phase("purge_removed_sources"):
                # A local marker can belong to a later build. Never let it
                # promote a verified, non-pending handoff to a destructive purge.
                pending = source_purge_pending(document)
                if not split or pending:
                    self.finish_source_purge(document)
                elif (ROOT / "internal/cache/source-removals.json").exists():
                    raise ValueError("Source removal was not pending at publication handoff")
        except Exception as error:
            outcome["source_purge"] = "pending"
            print(json.dumps({"cloudflare_publication": outcome}), flush=True)
            error.add_note(f"Catalog {generation} is active. Removed-source cleanup is pending.")
            raise
        # Only automatic retention is optional. Activation and mandatory source
        # removal keep their existing failure and checkpoint semantics.
        if split:
            outcome["source_purge"] = "completed" if pending else "not required"
        deferred = defer or self.pressure().defer_retention
        try:
            if not deferred:
                deferred = not self.prune("PRUNE", verify=False, automatic=True)
        except Exception as error:
            outcome["retention"] = "failed"
            print(json.dumps({"cloudflare_publication": outcome}), flush=True)
            if split:
                # Pages consumes artifacts only from successful updater runs.
                print(
                    f"::warning::Catalog {generation} published; retention cleanup failed "
                    f"({type(error).__name__}). Retry on the next publication or prune.",
                    flush=True,
                )
                return
            error.add_note(
                f"Catalog {generation} published successfully; retention cleanup failed. "
                "Cleanup remains pending and will be retried on a later publication or prune."
            )
            raise
        if deferred:
            self.transfers().add("d1_retention_deferrals")
        outcome["retention"] = "deferred" if deferred else "completed"
        print(json.dumps({"cloudflare_publication": outcome}), flush=True)

    def reserve_tip_ids(self, base, base_doc, tip_doc):
        # The checkpoint becomes stale at demotion, and the staging row can disappear.
        # Pin the verified registry on the next ready tip without changing its snapshot.
        digest = tip_doc["ids"]
        prior = base_doc.get("reserved_ids", base_doc["ids"])
        if digest == prior:
            return
        self.verify_document(base_doc, metadata_only=True)
        published = json.loads(self.verified_blob(digest))
        if merge_ids(json.loads(self.verified_blob(prior)), published) != published:
            raise ValueError("Tip is missing published ID reservations")
        base_doc["reserved_ids"] = digest
        self.put(base["manifest_key"], encode(base_doc))
        if self.document(base) != base_doc:
            raise ValueError("Could not persist tip ID reservations")

    def rewind_records(self, sequence):
        # Reopen only the versions visible at the verified base. A retained
        # rollback can leave several intervening versions without generation rows.
        self.cleanup_record_operations([
            ("DELETE FROM catalog_records WHERE from_seq>?", [sequence]),
            ("UPDATE catalog_records SET to_seq=NULL WHERE to_seq>?", [sequence]),
        ])

    def purge_cursor(self, key, sequence):
        from scripts.cloudflare_checkpoint import missing

        try:
            body = self.get(key)
        except Exception as error:
            if not missing(error, key):
                print("::warning::Purge cursor unavailable; restarting scan", flush=True)
            return None
        try:
            saved = json.loads(body)
        except (ValueError, TypeError, RecursionError):
            return None
        if not isinstance(saved, dict) or saved.get("sequence") != sequence:
            return None
        cursor = saved.get("cursor")
        if type(cursor) is not int or not -(2**63) <= cursor < 2**63:
            return None

        # R2 can outlive a D1 restore, even with the same generation and sequence.
        # Check the entire skipped prefix in bounded chunks under the writer lock.
        # Neither a surviving boundary row nor a matching row count is proof.
        lower = None
        limit = 4 * D1_CLEANUP_SCAN_SIZE
        while True:
            page = self.cleanup_query(
                "SELECT max(rowid) AS last, count(*) AS n, max(from_seq) AS newest,"  # noqa: S608
                " count(to_seq) AS closed FROM (SELECT rowid,from_seq,to_seq FROM catalog_records"
                " WHERE rowid<=?" + (" AND rowid>?" if lower is not None else "")
                + " ORDER BY rowid LIMIT ?)",
                [cursor, *([lower] if lower is not None else []), limit],
            )[0]
            if page["closed"] or (page["n"] and page["newest"] > sequence):
                return None
            if page["n"] < limit or page["last"] == cursor:
                return cursor
            lower = page["last"]

    def purge_record_versions(self, sequence):
        operations = [
            (
                "DELETE FROM catalog_records WHERE NOT "
                "(from_seq<=? AND (to_seq IS NULL OR to_seq>?))",
                [sequence, sequence],
            ),
            ("UPDATE catalog_records SET to_seq=NULL WHERE to_seq>?", [sequence]),
        ]
        key = getattr(self, "_purge_progress_key", None)
        cursor = self.purge_cursor(key, sequence) if key else None
        limit = D1_CLEANUP_SCAN_SIZE
        completed = scanned = 0
        with Progress("d1_cleanup") as progress:
            while True:
                # Limit physical rows before filtering. Send only actionable rowids
                # and the page boundary, including when every version is current.
                page = self.cleanup_query(
                    "SELECT rowid_end, n, targets FROM ("  # noqa: S608
                    "SELECT max(rowid) AS rowid_end,"
                    " count(*) AS n, json_group_array(json_array(rowid,"
                    " CASE WHEN from_seq>? OR to_seq<=? THEN 1 ELSE 2 END))"
                    " FILTER (WHERE from_seq>? OR to_seq IS NOT NULL) AS targets"
                    " FROM (SELECT rowid,from_seq,to_seq FROM catalog_records"
                    + (" WHERE rowid>?" if cursor is not None else "")
                    + " ORDER BY rowid LIMIT ?))",
                    [*([sequence] * 3), *([cursor] if cursor is not None else []), limit],
                )[0]
                if not page["n"]:
                    return
                scanned += page["n"]
                rows = json.loads(page["targets"])
                completed = self.apply_cleanup_page(operations, rows, progress, completed, scanned)
                cursor = page["rowid_end"]
                if key:
                    body = encode({"sequence": sequence, "cursor": cursor})
                    try:
                        self.put(key, body)
                    except Exception:
                        print("::warning::Continuing purge without cursor updates", flush=True)
                        key = None
                if page["n"] < limit:
                    return
                # Amortize paced reads across sparse stretches, but cap work even
                # when the next page is unexpectedly dense.
                limit = D1_CLEANUP_SCAN_SIZE * (4 if len(rows) * 100 < limit else 1)

    def delete_obsolete(self, batch, operation):
        from scripts.cloudflare_checkpoint import evict_key

        # Never mix disposable cursors with required deletions: a request-level
        # failure would leave the outcome of the required keys unknown.
        cursors = {
            key for key in batch if re.fullmatch(r"generations/[a-f0-9]{24}\.json\.purge", key)
        }
        required = set(batch) - cursors

        def remove(keys):
            result = self.s3.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": key} for key in keys], "Quiet": True},
            )
            return {row["Key"] for row in result.get("Errors", [])}

        if required:
            failed = remove(required)
            for key in required - failed:
                if key.startswith("objects/"):
                    self.transfers().path(key[8:]).unlink(missing_ok=True)
                evict_key(self, key)
            if failed:
                raise RuntimeError(f"R2 {operation} could not delete all obsolete objects")
        if cursors:
            try:
                failed = remove(cursors)
            except Exception:
                failed = cursors
            if failed:
                print("::warning::Could not remove obsolete purge cursors", flush=True)

    def finish_source_purge(self, document):
        pending = source_purge_pending(document)
        if not pending and not (ROOT / "internal/cache/source-removals.json").exists():
            return
        active = self.active()
        if not active or active["generation"] != document["manifest"]["generation"]:
            raise ValueError("Source purge requires the active verified generation")
        if not pending:
            document["source_purge_pending"] = True
            self.put(active["manifest_key"], encode(document))
        sequence = active["seq"]
        # Older snapshots contain removed data and cannot remain restorable. Keep
        # the newly verified snapshot and all records visible in that snapshot.
        self.replayable_write("DELETE FROM catalog_generations WHERE seq<>?", [sequence])
        # The ordinary obsolete-generation sweep also removes this small sidecar.
        self._purge_progress_key = active["manifest_key"] + ".purge"
        try:
            self.purge_record_versions(sequence)
        finally:
            del self._purge_progress_key
        retained = {"objects/" + digest for digest in self.object_digests(document)}
        retained.add(active["manifest_key"])
        # The local build may lack inventories recovered in the active generation.
        retained_packages = set()
        for row in self.iter_records(document):
            if row["kind"] == "app":
                retained_packages.add(row["key"])
            if row["kind"] == "history_release":
                self._collect_external(row["data"], retained, prefix="objects/")
        # A checkpoint written before removal must never restore deleted content.
        clean_inputs(ROOT)
        clean_snapshots(ROOT, retained_packages=retained_packages)
        (ROOT / "internal/cache/source-removals.json").unlink(missing_ok=True)
        # The mandatory bucket sweep below also deletes stale checkpoint objects.
        self.checkpoint(cleanup_obsolete=False)
        from scripts.cloudflare_checkpoint import retained_keys

        retained.update(retained_keys(self, ROOT))
        obsolete = []
        scanned = 0
        with Progress("r2_list_source_purge") as progress:
            for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket):
                for item in page.get("Contents", []):
                    key = item["Key"]
                    if (
                        key.startswith(("objects/", "generations/", "checkpoints/"))
                        and key not in retained
                    ):
                        obsolete.append(key)
                scanned += len(page.get("Contents", []))
                progress.update(objects_scanned=scanned)

        self.transfers().parallel(
            lambda batch: self.delete_obsolete(batch, "source purge"),
            [obsolete[start : start + 1000] for start in range(0, len(obsolete), 1000)],
            operation="r2_delete_source_purge",
        )
        # Last write is the durable completion marker; a later publish retries
        # interrupted cleanup even when the catalog contents are unchanged.
        document["source_purge_pending"] = False
        self.put(active["manifest_key"], encode(document))
        print(f"Purged removed sources; processed {len(obsolete)} obsolete R2 objects")

    def upload_records(self, records, known, *, retired=(), archived=None):
        # Group references to existing keys. Building all the backup envelopes up
        # front duplicates millions of dictionaries while the catalog is resident.
        blocks = {}
        indexed = isinstance(records, dict)
        if indexed:
            for identity, row in records.items():
                kind, key = identity
                owner = None
                if kind == "patch":
                    owner = row.get("bundle_id")
                elif kind == "patch_package":
                    patch = records.get(("patch", row.get("patch_id")))
                    if patch and isinstance(patch.get("bundle_id"), str):
                        owner = patch["bundle_id"]
                prefix = hashlib.sha256(str(owner or key).encode()).hexdigest()[:2]
                blocks.setdefault((kind, prefix), []).append(identity)
        else:
            # Prebuilt envelopes can arrive in arbitrary order, including links first.
            records = list(records)
            owners = {
                item["key"]: item["data"]["bundle_id"] for item in records
                if item["kind"] == "patch" and isinstance(item["data"].get("bundle_id"), str)
            }
            for item in records:
                kind, row = item["kind"], item["data"]
                owner = row.get("bundle_id") if kind == "patch" else None
                if kind == "patch_package":
                    owner = owners.get(row.get("patch_id"))
                prefix = hashlib.sha256(str(owner or item["key"]).encode()).hexdigest()[:2]
                blocks.setdefault((kind, prefix), []).append(item)

        def upload(block):
            _, keys = block
            items = keys
            if indexed:
                # Preserve the old global sort within each immutable block.
                keys.sort()
                items = []
                for kind, key in keys:
                    row = records[kind, key]
                    item = {"kind": kind, "key": key, "data": row}
                    if (kind == "patch" and archived is not None and key in archived
                            and row["bundle_id"] in retired):
                        item["snapshot_compatibility"] = archived[key]
                    items.append(item)
            return self.blob(gzip.compress(encode(items), compresslevel=1, mtime=0), known)

        return self.transfers().parallel(
            upload, sorted(blocks.items()), operation="r2_upload_records",
        )

    def read_records(self, document):
        return list(self.iter_records(document))

    def iter_records(self, document):
        encoding = document.get("record_block_encoding", "json")
        if encoding not in ("json", "gzip"):
            raise ValueError("Unsupported record block encoding")
        self.transfers().prefetch(document["record_blocks"])
        for digest in document["record_blocks"]:
            body = self.verified_blob(digest)
            yield from json.loads(gzip.decompress(body) if encoding == "gzip" else body)

    def verify_document(self, document, skip_digests=(), *, metadata_only=False):
        files = document_files(document)
        record_digest = hashlib.sha256(encode(document["record_blocks"])).hexdigest()
        identity = [document["base_generation"], record_digest]
        if "identity_digest" in document:
            if document["identity_digest"] != document["ids"]:
                raise ValueError("Snapshot ID registry integrity mismatch")
            identity.append(document["identity_digest"])
        generation = hashlib.sha256(encode(identity)).hexdigest()[:24]
        if generation != document["manifest"]["generation"]:
            raise ValueError("Snapshot manifest integrity mismatch")
        if document["manifest"]["snapshot"] != "snapshots/" + generation:
            raise ValueError("Unsafe snapshot path")
        from scripts.generate_database import encoded

        if (
            hashlib.sha256(encoded(files)).hexdigest()[:24]
            != document["base_generation"]
        ):
            raise ValueError("Snapshot base integrity mismatch")
        if set(files) != set(document["manifest"]["files"]) | {"history.json"}:
            raise ValueError("Snapshot file set mismatch")
        for name, metadata in document["manifest"]["files"].items():
            if files.get(name) != metadata["sha256"]:
                raise ValueError("Snapshot file index mismatch")
        if document.get("record_block_encoding", "json") not in ("json", "gzip"):
            raise ValueError("Unsupported record block encoding")
        if "reserved_ids" in document and not (
            isinstance(document["reserved_ids"], str)
            and re.fullmatch(r"[a-f0-9]{64}", document["reserved_ids"])
        ):
            raise ValueError("Invalid ID reservations digest")
        if any(not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
               for digest in document.get("record_objects", [])):
            raise ValueError("Invalid external record object digest")
        if metadata_only:
            # Automatic retention only uses generations already verified before activation.
            return document
        self.transfers().prefetch(self.object_digests(document) - set(skip_digests), fresh=True)
        if document.get("refresh_inputs"):
            self.refresh_entries(document)
        if not skip_digests:
            seen = set()
            external = set()
            for row in self.iter_records(document):
                identity = row["kind"], row["key"]
                if identity in seen:
                    raise ValueError("Snapshot record count or identity mismatch")
                seen.add(identity)
                if row["kind"] != "history_release":
                    continue
                self._collect_external(row["data"], external)
            if len(seen) != document["record_count"]:
                raise ValueError("Snapshot record count or identity mismatch")
            if "record_objects" in document:
                # The fresh object audit above covered every digest in this index.
                if set(document["record_objects"]) != external:
                    raise ValueError("External record object index mismatch")
            else:
                # Legacy snapshots did not declare their external objects.
                self.transfers().prefetch(external, fresh=True)
        return document

    def verify_database(self, sequence, document):
        expected = {}
        for row in self.iter_records(document):
            body = encode(row["data"])
            digest = stored = hashlib.sha256(body).hexdigest()
            if row["kind"] == "history_release" and len(body) > INLINE_RECORD_BYTES:
                compact = self.compact_history_release(row["data"], digest)
                stored = hashlib.sha256(compact).hexdigest()
            expected[row["kind"], row["key"]] = (digest, stored)
            del body
        # Include the version in the cursor so a second visible copy of the last
        # record on a page cannot slip past verification on the next page.
        after = ("", "", 0)
        while True:
            rows = self.sql(VerificationRead(
                "SELECT kind,record_key,content_hash,from_seq,rowid AS rid,"
                "length(CAST(data AS BLOB)) AS bytes FROM catalog_records "
                "WHERE from_seq<=? AND (to_seq IS NULL OR to_seq>?) "
                "AND (kind,record_key,from_seq)>(?,?,?) "
                "ORDER BY kind,record_key,from_seq LIMIT 1000"
            ), [sequence, sequence, *after])
            # The hash column describes the original R2 record, not necessarily
            # the JSON served by D1. Limit body reads by bytes as well as row count.
            batch, size = {}, 0
            for row in rows:
                identity = row["kind"], row["record_key"]
                digests = expected.pop(identity, None)
                if not digests or digests[0] != row["content_hash"]:
                    raise GenerationMismatch("D1 generation does not match verified R2 records")
                if batch and size + row["bytes"] > 4_000_000:
                    self.verify_bodies(batch)
                    batch, size = {}, 0
                batch[row["rid"]] = digests[1]
                size += row["bytes"]
            if batch:
                self.verify_bodies(batch)
            if len(rows) < 1000:
                break
            last = rows[-1]
            after = last["kind"], last["record_key"], last["from_seq"]
        if expected:
            raise GenerationMismatch("D1 generation does not match verified R2 records")

    def verify_bodies(self, expected):
        rows = self.sql(VerificationRead(
            "SELECT rowid AS rid,data FROM catalog_records "
            "WHERE rowid IN (SELECT value FROM json_each(?))"
        ), [encode(list(expected)).decode()])
        for row in rows:
            digest = expected.pop(row["rid"], None)
            data = row["data"]
            if hashlib.sha256(data.encode()).hexdigest() != digest:
                # Legacy rows may have different whitespace or key ordering.
                legacy = json.loads(data, object_pairs_hook=_unique_record_fields)
                if record_hash(legacy) != digest:
                    raise GenerationMismatch("D1 generation body differs from verified R2 records")
        if expected:
            raise GenerationMismatch("D1 generation is missing record bodies")

    @staticmethod
    def _collect_external(row, digests, prefix=""):
        body = encode(row)
        if len(body) > INLINE_RECORD_BYTES:
            digests.add(prefix + hashlib.sha256(body).hexdigest())

    def _prepare_row(self, kind, row, known, *, old=None, record_objects=None):
        # Compare the original bytes, even if D1 will only serve a compact document.
        previous = record_hash(old) if old is not None else None
        body = encode(row)
        digest = hashlib.sha256(body).hexdigest()
        if len(body) > INLINE_RECORD_BYTES and kind == "history_release":
            # Unchanged originals also belong to the new generation's object index.
            if record_objects is not None:
                record_objects.add(digest)
            if previous == digest:
                return None
            if known is not None:  # Rebuild has already verified the original in R2.
                self.transfers()._upload_hashed(body, known, digest)
            del body
            body = self.compact_history_release(row, digest)
        elif previous == digest:
            return None
        elif len(body) > INLINE_RECORD_BYTES:
            raise ValueError("Record exceeds D1 row budget; publication refused")
        if len(body) > 1_900_000:
            raise ValueError("Record exceeds D1 row budget; publication refused")
        return body.decode(), digest

    def storage_row(self, kind, row, known=None):
        return self._prepare_row(kind, row, known if known is not None else set())[0]

    @staticmethod
    def compact_history_release(row, digest):
        compact = {
            key: value
            for key, value in row.items()
            if key not in ("raw_metadata", "assets", "bundle_assets", "changelog", "release_notes")
        }
        compact["document_key"] = digest
        compact["metadata_document_url"] = "/history/releases/" + row["id"] + "/document"
        return encode(compact)

    def _clear_r2_checkpoint(self):
        s3 = getattr(self, "s3", None)
        bucket = getattr(self, "bucket", None)
        if s3 is not None and bucket and hasattr(s3, "delete_objects"):
            from scripts.cloudflare_checkpoint import LEGACY_KEY, MANIFEST_KEY

            try:
                result = s3.delete_objects(
                    Bucket=bucket,
                    Delete={
                        "Objects": [{"Key": MANIFEST_KEY}, {"Key": LEGACY_KEY}],
                        "Quiet": True,
                    },
                )
                if result and result.get("Errors"):
                    print("Could not clear all R2 checkpoint pointers", flush=True)
            except Exception as error:
                print("Could not clear R2 checkpoint: " + str(error), flush=True)

    def restore_generation(self, row, document, confirmation):
        if confirmation != "RESTORE":
            raise ValueError("Restore requires --confirm RESTORE")
        self.verify_document(document)
        self.verify_database(row["seq"], document)
        active = self.active()
        if (
            active and active["seq"] == row["seq"]
            and active["generation"] == document["manifest"]["generation"]
        ):
            return
        self.replayable_write("UPDATE catalog_state SET active_seq=? WHERE id=1", [row["seq"]])
        self._clear_r2_checkpoint()

    def rebuild(self, document, confirmation):
        if confirmation != "REBUILD":
            raise ValueError("Database rebuild requires --confirm REBUILD")
        self.verify_document(document)
        records = self.read_records(document)
        # verify_document has just checked these originals remotely, including
        # legacy manifests without a record_objects index. Rebuild only D1 rows.
        # Explicit disaster recovery only. Verified R2 data is loaded before D1 is cleared.
        self.replayable_write("UPDATE catalog_state SET active_seq=NULL WHERE id=1")
        self.replayable_write("DELETE FROM catalog_records")
        self.replayable_write("DELETE FROM catalog_generations")
        manifest = document["manifest"]
        key = "generations/" + manifest["generation"] + ".json"
        self.replayable_write(
            "INSERT INTO catalog_generations(seq,generation,manifest_key,status)"
            " VALUES(1,?,?,'staging') ON CONFLICT DO NOTHING",
            [manifest["generation"], key],
        )
        batch = []
        for row in records:
            prepared = self._prepare_row(row["kind"], row["data"], None)
            batch.append((row["kind"], row["key"], 1, *prepared))
            if len(batch) == 200:
                self.insert_rows(batch)
                batch = []
        if batch:
            self.insert_rows(batch)
        if self.sql("SELECT COUNT(*) AS n FROM catalog_records")[0]["n"] != len(records):
            raise ValueError("Rebuilt D1 count mismatch")
        self.replayable_write("UPDATE catalog_generations SET status='ready' WHERE seq=1")
        self.replayable_write("UPDATE catalog_state SET active_seq=1 WHERE id=1")
        self._clear_r2_checkpoint()
        print("Rebuilt verified generation " + manifest["generation"])

    def insert_rows(self, rows, *, repair=False):
        conflict = " ON CONFLICT(kind,record_key,from_seq) DO NOTHING"
        if repair:
            # Only a matching staging generation may repair existing row bodies.
            # Identical rows stay untouched, including all their index entries.
            conflict = (
                " ON CONFLICT(kind,record_key,from_seq) DO UPDATE SET"
                " data=excluded.data,content_hash=excluded.content_hash,to_seq=NULL"
                " WHERE catalog_records.to_seq IS NOT NULL"
                " OR catalog_records.data<>excluded.data"
                " OR catalog_records.content_hash<>excluded.content_hash"
            )
        with Progress("insert_rows", len(rows)) as progress:
            batch, size = [], 2
            completed = 0

            def flush():
                nonlocal completed
                if not batch:
                    return
                self.bulk_write(
                    "INSERT INTO catalog_records(kind,record_key,from_seq,data,content_hash) "
                    "SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),"
                    "json_extract(value,'$[2]'),json_extract(value,'$[3]'),"
                    "json_extract(value,'$[4]') "
                    "FROM json_each(?) WHERE 1" + conflict,
                    [_batch_payload(batch)],
                )
                self.transfers().add("d1_insert_batches")
                completed += len(batch)
                progress.update(completed)

            for row in rows:
                fragment = encode(row)
                length = len(fragment) + 1
                if batch and (len(batch) >= D1_WRITE_BATCH_SIZE or size + length > 512_000):
                    flush()
                    batch, size = [], 2
                if length > 512_000:
                    self.bulk_write(
                        "INSERT INTO catalog_records(kind,record_key,from_seq,data,content_hash) "
                        "VALUES(?,?,?,?,?)" + conflict,
                        row,
                    )
                    self.transfers().add("d1_insert_batches")
                    completed += 1
                    progress.update(completed)
                    continue
                batch.append(fragment)
                size += length
            flush()

    def expire_rows(self, seq, keys):
        if not keys:
            return
        with Progress("expire_rows", len(keys)) as progress:
            batch, size = [], 2
            completed = 0

            def flush():
                nonlocal completed
                if not batch:
                    return
                self.bulk_write(
                    "UPDATE catalog_records SET to_seq=? WHERE to_seq IS NULL AND "
                    "(kind, record_key) IN ("
                    "SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') "
                    "FROM json_each(?)"
                    ")",
                    [seq, _batch_payload(batch)],
                )
                self.transfers().add("d1_expire_batches")
                completed += len(batch)
                progress.update(completed)

            for key in keys:
                fragment = encode(key)
                length = len(fragment) + 1
                if batch and (len(batch) >= D1_WRITE_BATCH_SIZE or size + length > 512_000):
                    flush()
                    batch, size = [], 2
                batch.append(fragment)
                size += length
            flush()

    def prune(self, confirmation, *, verify=True, automatic=False):
        with self.phase("retention"):
            return self._prune(confirmation, verify=verify, automatic=automatic)

    def _prune(self, confirmation, *, verify=True, automatic=False):
        retain = int(os.environ.get("CATALOG_RETENTION_GENERATIONS") or "8")
        if retain < 2:
            raise ValueError("CATALOG_RETENTION_GENERATIONS must be at least 2")
        generations = self.sql("SELECT * FROM catalog_generations ORDER BY seq DESC")
        if automatic and self.pressure().defer_retention:
            return False
        active = self.active()
        if automatic and self.pressure().defer_retention:
            return False
        keep = generations[:retain] + [
            row for row in generations
            if row["status"] == "staging" or (active and row["seq"] == active["seq"])
        ]
        # A demoted tip and an earlier interrupted import can fill the retention window.
        # The newest ready row still owns the published ID reservations after rollback.
        newest_ready = next((row for row in generations if row["status"] == "ready"), None)
        if newest_ready:
            keep.append(newest_ready)
        keep = list({row["seq"]: row for row in keep}.values())
        keys = {row["manifest_key"] for row in keep}
        objects = set()
        for row in keep:
            document = self.verify_document(self.document(row), metadata_only=not verify)
            objects.update(self.object_digests(document))
        # Legacy manifests did not index oversized D1 documents. Read only their
        # small D1 references, never all historical R2 record blocks for cleanup.
        for start in range(0, len(keep), 40):
            batch = keep[start:start + 40]  # Stay below D1's bound-parameter limit.
            visible = " OR ".join("(from_seq<=? AND (to_seq IS NULL OR to_seq>?))" for _ in batch)
            params = [number for row in batch for number in (row["seq"], row["seq"])]
            for row in self.sql(
                "SELECT DISTINCT json_extract(data,'$.document_key') AS digest "
                "FROM catalog_records WHERE kind='history_release' "
                "AND json_extract(data,'$.document_key') IS NOT NULL AND (" + visible + ")",
                params,
            ):
                digest = row["digest"]
                if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                    raise ValueError("Invalid retained document reference")
                objects.add(digest)
            if automatic and self.pressure().defer_retention:
                return False
        obsolete = [row for row in generations if row["manifest_key"] not in keys]
        from scripts.cloudflare_checkpoint import retained_keys

        checkpoints = retained_keys(self, ROOT)
        orphaned = []
        scanned = 0
        with Progress("r2_list_retention") as progress:
            for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket):
                for item in page.get("Contents", []):
                    key = item["Key"]
                    if (key.startswith("objects/") and key[8:] not in objects) or (
                        key.startswith("generations/") and key not in keys
                    ) or (key.startswith("checkpoints/") and key not in checkpoints):
                        orphaned.append(key)
                scanned += len(page.get("Contents", []))
                progress.update(objects_scanned=scanned)
        print(json.dumps({"retained_generations": len(keys), "old_generations": len(obsolete),
                          "orphaned_objects": len(orphaned), "dry_run": confirmation != "PRUNE"}))
        if confirmation != "PRUNE":
            return
        if not keep:
            raise ValueError("No recoverable generations; refusing retention cleanup")
        if obsolete or verify:
            # A normal unchanged refresh has no expired versions to remove.
            # Explicit maintenance can still clean previously orphaned D1 versions.
            floor = min(row["seq"] for row in keep)
            if not self.cleanup_record_operations(
                [("DELETE FROM catalog_records WHERE to_seq<=?", [floor])],
                automatic_retention=automatic,
            ):
                return False
        if obsolete:
            self.replayable_write(
                "DELETE FROM catalog_generations WHERE seq IN (SELECT value FROM json_each(?))",
                [encode([row["seq"] for row in obsolete]).decode()],
            )

        self.transfers().parallel(
            lambda batch: self.delete_obsolete(batch, "retention"),
            [orphaned[start:start + 1000] for start in range(0, len(orphaned), 1000)],
            operation="r2_delete_retention",
        )
        return True

    def provision(self):
        name = os.environ.get("CATALOG_D1_NAME") or "patch-bundle-registry"
        databases = self.api("GET", "/d1/database", params={"name": name, "per_page": 100})
        found = [row for row in databases if row["name"] == name]
        database = found[0] if found else self.api("POST", "/d1/database", json={"name": name})
        buckets = self.api("GET", "/r2/buckets")["buckets"]
        if not any(row["name"] == self.bucket for row in buckets):
            self.api("POST", "/r2/buckets", json={"name": self.bucket})
        print("CATALOG_D1_ID=" + database["uuid"])
        print("CATALOG_R2_BUCKET=" + self.bucket)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "operation",
        choices=[
            "provision",
            "publish",
            "resume-purge",
            "maintain",
            "seed",
            "download",
            "checkpoint",
            "resume",
            "verify",
            "restore",
            "rebuild",
            "prune",
        ],
    )
    parser.add_argument("--generation")
    parser.add_argument("--refresh-inputs", action="store_true")
    parser.add_argument("--notification-output", type=Path)
    parser.add_argument("--handoff", type=Path)
    parser.add_argument("--require-complete", action="store_true")
    parser.add_argument(
        "--metadata-only",
        action="store_true",
        help="Verify ready generation metadata without scanning R2 objects or D1 records",
    )
    parser.add_argument("--confirm")
    args = parser.parse_args()
    if args.operation == "maintain" and not args.handoff:
        parser.error("maintain requires --handoff")
    if args.handoff and args.operation not in ("publish", "maintain"):
        parser.error("--handoff is only supported for publish and maintain")
    if args.metadata_only and args.operation != "verify":
        parser.error("--metadata-only is only supported for verify")
    if args.operation in {"publish", "seed", "resume-purge", "maintain", "prune"}:
        from scripts.cloudflare_resources import monitor_resources

        with monitor_resources():
            run_operation(args)
    else:
        run_operation(args)


def run_operation(args):
    cloud = Cloud()
    started = time.perf_counter()
    try:
        if args.operation == "provision":
            cloud.provision()
        elif args.operation in ("publish", "seed"):
            cloud.publish(
                require_complete=args.operation == "publish",
                notification_output=args.notification_output,
                handoff=args.handoff,
            )
        elif args.operation == "maintain":
            cloud.maintain(args.handoff)
        elif args.operation == "resume-purge":
            cloud.resume_purge()
        elif args.operation == "checkpoint":
            try:
                cloud.checkpoint()
            except D1CooldownPending:
                # Only the final progress snapshot is optional after delivery
                # gates pass. Never bypass catalog identity checks to save it.
                if os.getenv("CATALOG_PURGE_COMPLETE") != "true":
                    raise
                print("::warning::Checkpoint deferred by D1 cooldown; no progress saved.",
                      flush=True)
        elif args.operation == "prune":
            cloud.prune(args.confirm)
        elif args.operation == "resume":
            cloud.restore_checkpoint()
        else:
            active = cloud.active()
            if args.operation == "rebuild":
                if not args.generation:
                    raise ValueError("Rebuild requires a verified R2 generation ID")
                if not re.fullmatch(r"[a-f0-9]{24}", args.generation):
                    raise ValueError("Invalid generation ID")
                document = json.loads(cloud.get("generations/" + args.generation + ".json"))
                cloud.rebuild(document, args.confirm)
                return
            if args.generation:
                rows = cloud.sql(
                    "SELECT * FROM catalog_generations WHERE generation=? AND status='ready'",
                    [args.generation],
                )
                if not rows:
                    raise ValueError("Unknown ready generation")
                active = rows[0]
            if not active:
                raise ValueError("No active catalog")
            document = cloud.document(active)
            if args.require_complete and not document["complete"]:
                raise ValueError("Historical backfill is not complete")
            if args.operation == "verify":
                cloud.verify_document(document, metadata_only=args.metadata_only)
                if not args.metadata_only:
                    cloud.verify_database(active["seq"], document)
                print(
                    json.dumps(
                        {
                            "generation": active["generation"],
                            "complete": document["complete"],
                            "verification": "metadata-only" if args.metadata_only else "full",
                        }
                    )
                )
            elif args.operation == "download":
                cloud.download_catalog(document, refresh_inputs=args.refresh_inputs)
            elif args.operation == "restore":
                cloud.restore_generation(active, document, args.confirm)
                print("Restored " + active["generation"])
    finally:
        try:
            cloud.report(args.operation, started)
        except (OSError, ValueError) as error:
            print("Could not save Cloudflare performance diagnostics: " + str(error), flush=True)
        try:
            metrics = getattr(cloud, "publication_metrics", {})
            outcome = metrics.get("publication_outcome", {})
            pending_generation = metrics.get("pending_source_purge_generation")
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary and (outcome or pending_generation):
                with open(summary, "a", encoding="utf-8") as output:
                    if pending_generation:
                        output.write(f"Catalog generation `{pending_generation}` remains active.\n")
                    else:
                        generation = outcome["generation"]
                        output.write(
                            f"Catalog generation `{generation}` published successfully.\n\n"
                            f"Retention cleanup: **{outcome['retention']}**.\n"
                        )
                    purge = outcome.get("source_purge")
                    if pending_generation or purge == "pending":
                        output.write("\nRemoved-source cleanup is **pending**.\n")
                    elif purge == "pending_at_activation":
                        output.write("\nRemoved-source cleanup was **pending** at activation.\n")
                    elif purge:
                        output.write(f"\nRemoved-source cleanup: **{purge}**.\n")
        except (OSError, ValueError) as error:
            # Diagnostics and a disposable cache must not mask the operation's outcome.
            print("Could not save Cloudflare publication summary: " + str(error), flush=True)
        cloud.close()


if __name__ == "__main__":
    main()
