"""Repair retained catalog aliases without discarding distinct historical artifacts."""

from collections import defaultdict

from scripts.catalog_records import release_bundle_links
from scripts.extraction_policy import patch_completeness_current
from scripts.release_assets import (
    auxiliary_bundle,
    canonical_bundle_type,
    catalog_file_hash,
    provider_digest_key,
    valid_file_hash,
)


def _archived_asset_categories(releases):
    categories = defaultdict(dict)
    for key, release in releases.items():
        for asset in release.get("bundle_assets", []):
            digest = provider_digest_key(asset.get("provider_digest"))
            if digest is None or isinstance(digest, str):
                categories[asset["url"], digest][key] = release.get("is_prerelease")
    return categories


def _matches_archived_asset(key, release, bundle, categories_by_asset):
    retired = release.get("availability") == "unavailable"
    bundle_retired = bundle.get("availability") == "unavailable"
    if "bundle_assets" not in release:
        # Preserve existing links for older active records without attachment metadata.
        return not retired
    # A release without a checksum is still a candidate when a newer release adds one.
    url = bundle.get("download_url")
    matches = dict(categories_by_asset.get((url, None), {}))
    digest = provider_digest_key(bundle.get("provider_digest"))
    if isinstance(digest, str):
        matches.update(categories_by_asset.get((url, digest), {}))
    checksum = digest if valid_file_hash(digest) else bundle.get("file_hash")
    confirmed = (
        categories_by_asset.get((url, checksum.lower()), {}) if valid_file_hash(checksum) else {}
    )
    matches.update(confirmed)
    if key not in matches:
        return False
    if len(matches) == 1:
        return True
    category = bundle.get("is_prerelease")
    categories = matches.values()
    if category is not None and None not in categories:
        if matches[key] != category:
            return False
        if sum(flag == category for flag in categories) == 1:
            return True
    # Recreated releases can both point to the same bytes after their bundle IDs are merged.
    if key in confirmed and (
        matches[key] == category or all(flag == matches[key] for flag in categories)
    ):
        return True
    return retired == bundle_retired


def reconcile_retained_records(records):
    bundles = {key: row for (kind, key), row in records.items() if kind == "bundle"}
    releases_by_tag = defaultdict(dict)
    for (kind, key), row in records.items():
        if kind == "history_release":
            releases_by_tag[row.get("source_id"), row.get("version")][key] = row
    reused_tags = {
        tag: _archived_asset_categories(releases)
        for tag, releases in releases_by_tag.items() if len(releases) > 1
    }
    patches_by_bundle = {}
    for (kind, _), row in records.items():
        if kind == "patch":
            patches_by_bundle.setdefault(row["bundle_id"], []).append(row)
    metadata_bundles = set(patches_by_bundle)
    canonical = {}
    aliases = {}
    invalid = set()
    outdated = set()
    for key, row in sorted(
        bundles.items(), key=lambda item: (item[1].get("availability") == "unavailable", item[0])
    ):
        if auxiliary_bundle({"url": row.get("download_url") or ""}):
            invalid.add(key)
            continue
        file_hash = catalog_file_hash(row)
        if row.get("file_hash") is not None and file_hash is None:
            bundles[key] = row = {**row, "file_hash": None}
        if row.get("metadata_status") == "verified" and (
            file_hash is None or not patch_completeness_current(
                canonical_bundle_type(row.get("bundle_type")),
                row.get("extracted_patch_count", row.get("patch_count")),
                row.get("patch_completeness_version", 0),
                patches_by_bundle.get(key, []),
            )
        ):
            outdated.add(key)
            bundles[key] = row = {
                **row,
                "metadata_status": "unverified",
                "patch_count": 0,
                "need_patches_update": True,
            }
        # Without a binary hash, matching URLs cannot prove artifact identity.
        if file_hash is None:
            continue
        identity = (
            row["source_id"],
            row["version"],
            bool(row.get("is_prerelease")),
            row.get("download_url"),
            file_hash.lower(),
            canonical_bundle_type(row.get("bundle_type")),
        )
        if identity in canonical:
            selected_key = canonical[identity]
            selected = bundles[selected_key]
            selected_metadata = (
                selected.get("patch_list_available") or selected_key in metadata_bundles
            )
            available_metadata = row.get("patch_list_available") or key in metadata_bundles
            # An older alias can contain a fuller verified extraction of the same binary.
            # Keep it until the selected identity covers at least that many patches.
            selected_count = max(selected.get("patch_count") or 0,
                                 len(patches_by_bundle.get(selected_key, [])))
            available_count = max(row.get("patch_count") or 0,
                                  len(patches_by_bundle.get(key, [])))
            selected_covers_verified = selected.get("metadata_status") == "verified" and (
                row.get("metadata_status") != "verified" or selected_count >= available_count
            )
            if selected_covers_verified or (
                row.get("metadata_status") != "verified"
                and (selected_metadata or not available_metadata)
            ):
                aliases[key] = selected_key
        else:
            canonical[identity] = key
    removed = invalid | aliases.keys()
    removed_patches = {
        key
        for (kind, key), row in records.items()
        if kind == "patch" and row["bundle_id"] in removed
    }
    result = {}
    for (kind, key), row in records.items():
        if kind == "bundle" and key in removed:
            continue
        if kind == "patch" and key in removed_patches:
            continue
        if kind == "patch_package" and row["patch_id"] in removed_patches:
            continue
        if kind == "bundle":
            row = bundles[key]
        elif kind == "patch" and row["bundle_id"] in outdated:
            row = {**row, "metadata_status": "unverified"}
        if kind == "history_release":
            ids = {
                aliases.get(identifier, identifier) for identifier in row.get("bundle_ids", [])
                if identifier not in invalid
            } & bundles.keys()
            if "source_id" in row and "version" in row:
                # A release ID survives tag renames. Its bundle links belong to the current tag.
                release = row["source_id"], row["version"]
                # A recreated tag can have several archived releases with different binaries.
                categories = reused_tags.get(release)
                matching = {
                    identifier: bundles[identifier] for identifier in ids
                    if (bundles[identifier]["source_id"], bundles[identifier]["version"]) == release
                    and (categories is None or _matches_archived_asset(
                        key, row, bundles[identifier], categories
                    ))
                }
                row = {**row, **release_bundle_links(matching)}
            else:
                row = {**row, "bundle_ids": sorted(ids)}
        result[(kind, key)] = row
    return result
