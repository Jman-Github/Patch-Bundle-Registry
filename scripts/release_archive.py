"""Persist public release metadata independently of patch extraction and channel pointers."""

import hashlib
import json
from datetime import UTC, datetime

try:
    from scripts.git_hosts import normalize_source
    from scripts.release_assets import release_assets, release_page_url
    from scripts.release_history import release_is_prerelease, timestamp_rank
    from scripts.reseam_changelog import (
        publisher_release_notes,
        reseam_asset_revision,
        reseam_metadata_asset,
        reseam_notes_for_tag,
    )
    from scripts.source_policy import source_availability
except ModuleNotFoundError:
    from git_hosts import normalize_source
    from release_assets import release_assets, release_page_url
    from release_history import release_is_prerelease, timestamp_rank
    from reseam_changelog import (
        publisher_release_notes,
        reseam_asset_revision,
        reseam_metadata_asset,
        reseam_notes_for_tag,
    )
    from source_policy import source_availability


def stable_id(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:24]


def tag_lookup_rank(row):
    # Older archives used True for the first fallback. A position preserves the
    # order of earlier owners when the current owner moves to another tag.
    return (
        -row.get("identity_tag_fallback", 0),
        row.get("availability") == "available",
        timestamp_rank(row.get("last_verified_at")),
        timestamp_rank(row.get("first_seen_at")),
    )


class ArchiveReleaseIds:
    def __init__(self, records):
        self.records = records
        self.by_upstream_id = {}
        self.by_tag = {}

        for identity, row in records.items():
            source = row["source_url"].lower()
            if row.get("upstream_id") is not None:
                self.by_upstream_id[source, str(row["upstream_id"])] = identity
            if tag := row.get("identity_tag", row.get("tag")):
                previous = self.by_tag.get((source, tag))
                if previous is None or tag_lookup_rank(row) > tag_lookup_rank(records[previous]):
                    self.by_tag[source, tag] = identity

    def identify(self, source, releases):
        """Assign each published release its archive ID, preserving provider order."""
        source = source.lower()
        published = [r for r in releases if not r.get("draft") and not r.get("upcoming_release")]
        assigned = [None] * len(published)
        claimed = set()
        # A stable upstream ID takes precedence if its old tag now belongs to another release.
        id_first = sorted(enumerate(published), key=lambda item: item[1].get("id") is None)
        for index, release in id_first:
            tag = release.get("tag_name")
            tagged = self.by_tag.get((source, tag))
            upstream_id = release.get("id")
            if upstream_id is None:
                if not tag:
                    raise ValueError("Release has neither an upstream ID nor a tag")
                kind, value = "tag", tag
                identity = tagged
            else:
                kind, value = "id", str(upstream_id)
                identity = self.by_upstream_id.get((source, value))
                if identity is None and tagged and self.records[tagged].get("upstream_id") is None:
                    identity = tagged
            if identity is None or identity in claimed:
                identity = stable_id(source, value)
                disambiguator = 0
                while identity in self.records or identity in claimed:
                    identity = stable_id(source, kind, value, disambiguator)
                    disambiguator += 1
            assigned[index] = identity
            claimed.add(identity)
        return zip(published, assigned, strict=True)


def reconcile_archive(root, inventory, release_sets):
    path = root / "internal/cache/history/archive.json"
    try:
        archive = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        archive = {"releases": {}, "sources": {}}
    if not isinstance(archive, dict) or not all(
        isinstance(archive.get(key), dict) for key in ("releases", "sources")
    ):
        raise ValueError("Invalid historical archive; refusing to overwrite it")
    now = datetime.now(UTC).isoformat()
    availability = source_availability(root)
    configured = {}
    disabled = set()
    for settings in inventory.values():
        if isinstance(settings, dict) and settings.get("patches"):
            url = normalize_source(settings["patches"], root)
            canonical = url.lower()
            configured[canonical] = url
            if settings.get("disabled", False):
                disabled.add(canonical)
    release_ids = ArchiveReleaseIds(archive["releases"])
    releases_by_source = {}
    for identity, record in archive["releases"].items():
        releases_by_source.setdefault(record["source_id"], {})[identity] = record
    for canonical, url in configured.items():
        previous_state = dict(archive["sources"].get(canonical, {}))
        source_id = hashlib.sha256(canonical.encode()).hexdigest()[:16]
        state = archive["sources"].setdefault(canonical, {})
        state.update(source_id=source_id, source_url=url, configured=True)
        required = canonical not in disabled
        state["required"] = required
        if not required:
            state.update(status="disabled", error="Explicitly disabled in sources.json")
            if (
                previous_state.get("status") == "disabled"
                and previous_state.get("required") is False
                and "checked_at" in previous_state
            ):
                state["checked_at"] = previous_state["checked_at"]
            else:
                state["checked_at"] = now
            continue
        releases = release_sets.get(canonical)
        if releases is None:
            reason = availability.get(canonical)
            error = "Complete upstream inventory unavailable"
            error_msg = f"{error}: {reason}" if reason else error
            state.update(status="incomplete", error=error_msg)
            if (
                previous_state.get("status") == "incomplete"
                and previous_state.get("error") == error_msg
                and "checked_at" in previous_state
            ):
                state["checked_at"] = previous_state["checked_at"]
            else:
                state["checked_at"] = now
            continue
        seen = set()
        rollback = archive.get("rollback")
        observations, displaced = [], {}
        previous_releases = releases_by_source.get(source_id, {})
        for release, identity in release_ids.identify(canonical, releases):
            upstream_id = release.get("id")
            tag = release.get("tag_name")
            seen.add(identity)
            if rollback:
                observations.append([identity, upstream_id, tag])
            keys = (
                "id",
                "node_id",
                "name",
                "tag_name",
                "body",
                "description",
                "html_url",
                "url",
                "created_at",
                "published_at",
                "updated_at",
                "released_at",
                "target_commitish",
                "commit",
                "assets",
                "_links",
                "prerelease",
            )
            raw = {key: release[key] for key in keys if key in release}
            previous = archive["releases"].get(identity, {})
            if rollback and rollback["scans"].get(canonical) and previous and (
                previous.get("tag") != tag
                or previous.get("raw_metadata", {}).get("id") != upstream_id
            ):
                # Only save a prior row when a new binding would overwrite its metadata.
                displaced[identity] = previous
            text = publisher_release_notes(release)
            reseam_asset = reseam_metadata_asset(url, release)
            reseam_revision = (
                reseam_asset_revision(release, reseam_asset) if reseam_asset else None
            )
            reseam_info = reseam_notes_for_tag(release)
            if (
                reseam_asset
                and reseam_info.get("url") == reseam_asset
                and reseam_info.get("revision") == reseam_revision
            ):
                checked = reseam_info.get("verified", True)
                reseam_description = reseam_info.get("description") if checked else None
                attempted_at = None if checked else now
            elif (reseam_asset and previous.get("tag") == tag
                  and previous.get("reseam_metadata_url") == reseam_asset
                  and previous.get("reseam_metadata_revision") == reseam_revision):
                checked = previous.get("reseam_metadata_checked", False)
                reseam_description = previous.get("reseam_metadata_description")
                attempted_at = previous.get("reseam_metadata_attempted_at")
            else:
                checked, reseam_description = False, None
                attempted_at = None
            if isinstance(reseam_description, str) and reseam_description.strip():
                text = reseam_description
            if text is None:
                # Preserve the legacy representation of genuinely empty notes.
                text = release.get("body")
                if text is None:
                    text = release.get("description")
            record = {
                "id": identity,
                "source_id": source_id,
                "source_url": url,
                "upstream_id": (
                    str(upstream_id) if upstream_id is not None else previous.get("upstream_id")
                ),
                "name": release.get("name"),
                "tag": tag,
                "version": tag,
                "is_prerelease": release_is_prerelease(release),
                "draft": False,
                "created_at": release.get("created_at"),
                "published_at": release.get("published_at") or release.get("released_at"),
                "updated_at": release.get("updated_at"),
                "changelog": text,
                "release_notes": text,
                "release_url": release_page_url(release),
                "target_commitish": release.get("target_commitish"),
                "assets": raw.get("assets", []),
                "bundle_assets": release_assets(release),
                "raw_metadata": raw,
                "availability": "available",
                "last_verified_at": now,
                "binary_archived": False,
            }
            if reseam_asset and (checked or attempted_at):
                record["reseam_metadata_url"] = reseam_asset
                record["reseam_metadata_revision"] = reseam_revision
                record["reseam_metadata_checked"] = bool(checked)
                record["reseam_metadata_description"] = reseam_description
                if attempted_at and not checked:
                    record["reseam_metadata_attempted_at"] = attempted_at
            record["first_seen_at"] = previous.get("first_seen_at", now)
            if previous:
                ignored = {"first_seen_at", "last_verified_at"}
                if {k: v for k, v in record.items() if k not in ignored} == {
                    k: v for k, v in previous.items() if k not in ignored
                }:
                    record["last_verified_at"] = previous.get("last_verified_at", now)
            archive["releases"][identity] = record
        if rollback:
            # A checkpoint may survive several successful scans of a rolled-back
            # catalog. A later ID-less page can erase evidence of a tag rename.
            scans = rollback["scans"].setdefault(canonical, [])
            if not scans or scans[-1][1] != observations:
                scans.append([now, observations, displaced])
        releases_changed = any(identity not in previous_releases for identity in seen)
        for identity, previous in previous_releases.items():
            if identity not in seen:
                if previous.get("availability") != "unavailable":
                    previous.update(availability="unavailable", last_verified_at=now)
                    releases_changed = True
            elif not releases_changed:
                current = archive["releases"][identity]
                if current != previous:
                    ignored = {"first_seen_at", "last_verified_at"}
                    releases_changed = {k: v for k, v in current.items() if k not in ignored} != {
                        k: v for k, v in previous.items() if k not in ignored
                    }
        state.update(status="complete", error=None, upstream_count=len(seen))
        if (
            not releases_changed
            and previous_state.get("status") == "complete"
            and previous_state.get("error") is None
            and previous_state.get("upstream_count") == len(seen)
            and "checked_at" in previous_state
            and "verified_at" in previous_state
        ):
            state["checked_at"] = previous_state["checked_at"]
            state["verified_at"] = previous_state["verified_at"]
        else:
            state["checked_at"] = now
            state["verified_at"] = now
    if "rollback" in archive:
        scans = archive["rollback"]["scans"]
        for url in scans.keys() - configured:
            del scans[url]
    archive["sources"] = {key: row for key, row in archive["sources"].items() if key in configured}
    archive["releases"] = {
        key: row
        for key, row in archive["releases"].items()
        if row["source_url"].lower() in configured
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(archive, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(path)
    return archive
