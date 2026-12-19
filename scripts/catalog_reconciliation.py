"""Repair retained catalog aliases without discarding distinct historical artifacts."""

from collections import defaultdict

from scripts.catalog_records import release_bundle_links
from scripts.extraction_policy import is_internal_patch, patch_completeness_current
from scripts.release_archive import ArchiveReleaseIds, tag_lookup_rank
from scripts.release_assets import (
    auxiliary_bundle,
    canonical_bundle_type,
    catalog_file_hash,
    provider_digest_key,
    valid_file_hash,
)
from scripts.release_history import timestamp_rank


def _divergent_sources(published, pending, restored):
    # A checkpoint can contain several observations of a renamed or recreated tag.
    # Replaying them as one page can transfer the first release's ID to its successor.
    # For rollback we know the starting archive. On resume, a tag change is new work
    # only if it was observed after the published record, not during that same scan.
    lineage = pending if restored is None else restored
    divergent, missing = set(), {}
    for key, row in published.items():
        saved = lineage.get(key)
        if not saved and key not in pending:
            missing[key] = row
            continue
        if (
            not saved or not row.get("first_seen_at")
            or saved.get("first_seen_at") != row["first_seen_at"]
            or (
                row.get("upstream_id") is not None
                and saved.get("upstream_id") != row["upstream_id"]
            )
            or (
                saved.get("tag") != row.get("tag")
                and (restored is not None or timestamp_rank(saved.get("last_verified_at"))
                     <= timestamp_rank(row.get("last_verified_at")))
            )
        ):
            divergent.add(row["source_url"].lower())
    if restored is not None:
        # A reused tag can change owner solely through availability or recency.
        # Compare the same ranked lookup that discovery uses for ID-less releases.
        old_tags = ArchiveReleaseIds(restored).by_tag
        for tag, key in ArchiveReleaseIds(published).by_tag.items():
            if tag in old_tags and old_tags[tag] != key:
                divergent.add(tag[0])
    if missing:
        # An unrelated tip-only release is merged separately and cannot reassign an ID.
        extra = ArchiveReleaseIds(missing)
        for row in pending.values():
            source = row["source_url"].lower()
            if ((source, row.get("tag")) in extra.by_tag
                    or (source, str(row.get("upstream_id"))) in extra.by_upstream_id):
                divergent.add(source)
    return divergent


def inherited_tag_hints(published, restored, sources):
    """Keep the tip's tag lookup when a restored source has no new observations."""
    if not sources:
        return {}

    def candidates(rows):
        groups = defaultdict(list)
        for key, row in rows.items():
            source = row["source_url"].lower()
            if source in sources and key in published:
                groups[source, row.get("identity_tag", row.get("tag"))].append(key)
        for (_, tag), keys in groups.items():
            if tag and len(keys) > 1:
                keys.sort(key=lambda key: tag_lookup_rank(rows[key]), reverse=True)
        return groups

    prior = candidates(restored)
    hints = {}
    for (source, tag), keys in candidates(published).items():
        if keys == prior.get((source, tag)):
            continue
        # Tip-only releases are retained as unavailable. Their verification
        # dates can outrank a restored owner once both records are retired.
        for position, key in enumerate(keys):
            row = published[key]
            old = restored.get(key, row)
            if old["source_url"].lower() != source or (
                old.get("upstream_id") is not None and old["upstream_id"] != row.get("upstream_id")
            ):
                continue
            previous = old.get("identity_tag", old.get("tag"))
            fallback = position if tag else 0
            if (tag, fallback) != (previous, old.get("identity_tag_fallback", 0)):
                hints[key] = tag, fallback
    return hints


def with_tag_lookup(row, tag, fallback):
    # Keep restored publisher fields intact. Discovery drops both hints when
    # it builds a fresh record from a provider observation.
    row = dict(row)
    row.pop("identity_tag", None)
    row.pop("identity_tag_fallback", None)
    if tag != row.get("tag"):
        row["identity_tag"] = tag
    if fallback:
        row["identity_tag_fallback"] = fallback
    return row


def _replay_scans(published, pending, scans, restored):
    """Repeat ID assignment in observation order, never copying rolled-back publisher data."""
    known = published.copy()
    owners, last_ids, replaced = {}, {}, {}
    for stamp, observations, displaced in scans:
        for key, prior in displaced.items():
            identity = last_ids.get(key)
            if identity is not None and owners[identity] == key:
                replaced[identity] = prior
        if any(key not in pending for key, _, _ in observations):
            raise ValueError("Rollback observation has no matching release")
        page = [{"key": key, "id": number, "tag_name": tag} for key, number, tag in observations]
        seen = set()
        if page:
            source = pending[page[0]["key"]]["source_url"].lower()
            for raw, identity in ArchiveReleaseIds(known).identify(source, page):
                seen.add(identity)
                owners[identity] = raw["key"]
                last_ids[raw["key"]] = identity
                replaced.pop(identity, None)
                previous = known.get(identity, {})
                number = raw["id"]
                known[identity] = {
                    "source_url": source, "tag": raw["tag_name"], "availability": "available",
                    "upstream_id": (str(number) if number is not None
                                    else previous.get("upstream_id")),
                    "first_seen_at": previous.get("first_seen_at", stamp),
                    "last_verified_at": stamp,
                }
        for identity, row in known.items():
            if identity not in seen and row.get("availability") == "available":
                known[identity] = {
                    **row, "availability": "unavailable", "last_verified_at": stamp,
                }

    updates = dict.fromkeys(pending)
    for identity in known.keys() - owners.keys():
        # An empty page still retires the tip's live owner. Future tag-only
        # lookups need that ranking, not the restored generation's timestamps.
        assigned = known[identity]
        row = with_tag_lookup(
            restored.get(identity, assigned), assigned.get("identity_tag", assigned.get("tag")),
            assigned.get("identity_tag_fallback"),
        )
        row.update(
            availability="unavailable", upstream_id=assigned.get("upstream_id"),
            last_verified_at=assigned.get("last_verified_at"),
        )
        updates[identity] = row
    for identity, key in owners.items():
        row, assigned = replaced.get(identity, pending[key]), known[identity]
        updates[identity] = {
            **row, "id": identity, "upstream_id": assigned["upstream_id"],
            "first_seen_at": assigned["first_seen_at"], "availability": assigned["availability"],
        }
        # An unchanged payload can still belong to a different release at the tip.
        # Its provisional verification date can even predate that release's creation.
        if identity in replaced or updates[identity] != row:
            # An edit to notes or assets advances the payload date without
            # adding a scan when the provider IDs and tags stay the same.
            updates[identity]["last_verified_at"] = max(
                assigned["last_verified_at"], row.get("last_verified_at"), key=timestamp_rank
            )
    return {key: row for key, row in updates.items() if row != pending.get(key)}


def rediscovered_releases(published, pending, *, restored=None, scans=None):
    """Map old archive keys to corrected releases, or None for superseded tombstones."""
    updates = {}
    if not published or not (pending or scans):
        return updates
    replay = {url for url, pages in (scans or {}).items() if pages}
    if replay:
        previous, observed = defaultdict(dict), defaultdict(dict)
        for rows, grouped in ((published, previous), (pending, observed)):
            for key, row in rows.items():
                source = row["source_url"].lower()
                if source in replay:
                    grouped[source][key] = row
        for url, rows in previous.items():
            updates.update(_replay_scans(rows, observed[url], scans[url], restored or {}))
        if all(row["source_url"].lower() in replay for row in pending.values()):
            return updates
    divergent = _divergent_sources(published, pending, restored) - replay
    if not divergent:
        return updates
    retired = set()
    by_source = defaultdict(list)
    for key, row in pending.items():
        if row["source_url"].lower() not in divergent:
            continue
        upstream, tag = row.get("upstream_id"), row.get("tag")
        if upstream is None and not tag:
            continue
        previous = published.get(key)
        saved = previous if restored is None else restored.get(key)
        inherited = saved and (upstream is None or upstream == saved.get("upstream_id"))
        if (previous and inherited and row.get("availability") == "unavailable"
                and row.get("first_seen_at")
                and row["first_seen_at"] == saved.get("first_seen_at")):
            # Only inherited tombstones can yield their keys to a renamed release.
            # A successor seen by an interrupted scan can share the original first_seen_at.
            retired.add(key)
            if upstream is None and previous.get("upstream_id") is not None:
                updates[key] = {**row, "upstream_id": previous["upstream_id"]}
            continue
        # Discovery inherits the last known ID when the provider omits it. After
        # rollback the published tag index can be newer than that inherited ID.
        raw = row.get("raw_metadata")
        if (inherited and tag and isinstance(raw, dict)
                and raw.get("tag_name") == tag and raw.get("id") is None):
            upstream = None
        by_source[row["source_url"].lower()].append({"key": key, "id": upstream, "tag_name": tag})

    identities = ArchiveReleaseIds(published)
    for source, candidates in by_source.items():
        # Assign the entire page together. Moving a numbered release can free
        # or occupy a numeric tag's key even when that tag was never published.
        # Earlier numbered owners must claim their keys before a recreated tag.
        candidates.sort(key=lambda item: pending[item["key"]].get("availability") != "unavailable")
        for candidate, identity in identities.identify(source, candidates):
            key = candidate["key"]
            row = pending[key]
            if identity in retired:
                updates[identity] = None
            original = published.get(identity, {})
            upstream = candidate["id"] or original.get("upstream_id")
            first = original.get("first_seen_at", row.get("first_seen_at"))
            if (not original and key in published and first and row.get("last_verified_at")
                    and first == published[key].get("first_seen_at")):
                # A recreated tag inherited its predecessor's first observation.
                first = row["last_verified_at"]
            if (key != identity or upstream != row.get("upstream_id")
                    or first != row.get("first_seen_at")):
                updates[key] = {
                    **row, "id": identity, "upstream_id": upstream, "first_seen_at": first,
                }
    return updates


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
    normalized_hashes = {}
    inventory_sizes = {}
    for key, row in list(bundles.items()):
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
                patches_by_bundle.get(key, []), runtime=row.get("patcher_runtime"),
            )
        ):
            outdated.add(key)
            bundles[key] = row = {
                **row,
                "metadata_status": "unverified",
                "patch_count": 0,
                "need_patches_update": not row.get("extraction_terminal"),
            }
        normalized_hashes[key] = file_hash
        # An older summary may count patches that were never retained, including helpers.
        stored = sum(not is_internal_patch(patch) for patch in patches_by_bundle.get(key, ()))
        reported = row.get("patch_count")
        inventory_sizes[key] = stored, max(stored, reported if type(reported) is int else 0)

    for key, row in sorted(
        ((k, v) for k, v in bundles.items() if k not in invalid),
        key=lambda item: (
            item[1].get("availability") == "unavailable",
            item[1].get("metadata_status") != "verified",
            -inventory_sizes[item[0]][0],
            -inventory_sizes[item[0]][1],
            not (item[1].get("patch_list_available") or item[0] in metadata_bundles),
            item[0],
        ),
    ):
        file_hash = normalized_hashes[key]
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
            selected_stored, selected_count = inventory_sizes[selected_key]
            available_stored, available_count = inventory_sizes[key]
            selected_complete = (
                selected.get("metadata_status") == "verified"
                and selected.get("patch_list_available") is not False
                and selected_stored == selected_count
            )
            if row.get("metadata_status") == "verified":
                covered = selected_complete and selected_stored >= available_count
            else:
                covered = selected_complete or (
                    selected_stored >= available_stored
                    and (selected_metadata or not available_metadata)
                )
            if covered:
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
    for identity, row in records.items():
        kind, key = identity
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
        result[identity] = row
    return result
