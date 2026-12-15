"""Bounded, optional release-note enrichment from Reseam's per-release patches.json."""

import asyncio
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urljoin, urlsplit

from httpx import HTTPError, InvalidURL

try:
    from scripts.git_hosts import auth_headers, release_origin
    from scripts.release_assets import (
        asset_extension,
        choose_patch_bundle,
        release_assets,
        sha256_value,
    )
except ModuleNotFoundError:
    from git_hosts import auth_headers, release_origin
    from release_assets import asset_extension, choose_patch_bundle, release_assets, sha256_value

MAX_RESEAM_JSON_BYTES = 2 * 1024 * 1024
MAX_RESEAM_NOTES_BYTES = 128 * 1024
MAX_RESEAM_DOWNLOADS_PER_RUN = 12
FAILED_RETRY_DELAY = timedelta(minutes=30)


def _attachment_origin(repository):
    # Attachments always use HTTPS, including for a repository configured with an HTTP URL.
    return release_origin(urlsplit(repository)._replace(scheme="https").geturl())


def reseam_metadata_asset(repository: str, release: Mapping) -> str | None:
    """Only accept an unambiguous patches.json uploaded alongside a Reseam artifact."""
    assets = release_assets(release)
    bundle = choose_patch_bundle(assets)
    if not bundle or asset_extension(bundle) != ".reseam":
        return None
    origin = _attachment_origin(repository)
    bundle_path = urlsplit(bundle["url"]).path.rsplit("/", 1)[0]
    candidates = []
    for asset in assets:
        url = asset["url"]
        parsed = urlsplit(url)
        if (
            asset["name"].lower() == "patches.json"
            and unquote(parsed.path.rsplit("/", 1)[-1]).lower() == "patches.json"
            and parsed.path.rsplit("/", 1)[0] == bundle_path
            and parsed.scheme == "https"
            and "@" not in parsed.netloc
            and not parsed.fragment
            and release_origin(url) == origin
        ):
            candidates.append(url)
    return candidates[0] if len(candidates) == 1 else None


def _reseam_asset_identity(release: Mapping, url: str) -> tuple[str, str | None]:
    assets = release.get("assets", [])
    if isinstance(assets, Mapping):
        assets = assets.get("links", [])
    matches = [
        asset for asset in assets if isinstance(asset, Mapping)
        and str(asset.get("name") or "").lower() == "patches.json"
        and (asset.get("browser_download_url") or asset.get("direct_asset_url")
             or asset.get("url")) == url
    ] if isinstance(assets, list) else []
    fields = ("id", "uuid", "digest", "size", "updated_at", "created_at")
    metadata = [
        [asset.get(key) for key in fields] for asset in matches
    ]
    checksum = sha256_value(matches[0].get("digest")) if len(matches) == 1 else None
    revision = [url, metadata]
    if checksum is not None:
        # Previously cached notes with a declared digest were accepted without checking the bytes.
        revision.append("verified-sha256")
    encoded = json.dumps(revision, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest(), checksum


def reseam_asset_revision(release: Mapping, url: str) -> str:
    """Detect replaced upstream release assets even when their download URL is unchanged."""
    return _reseam_asset_identity(release, url)[0]


def _notes_by_version(document: object) -> dict[str, str | None]:
    """Index unambiguous versions. A present null means the publisher supplied no notes."""
    if not isinstance(document, dict) or not isinstance(document.get("releases"), list):
        return {}
    result = {}
    seen = set()
    for row in document["releases"]:
        if not isinstance(row, dict) or not isinstance(row.get("version"), str):
            continue
        version = row["version"].removeprefix("v")
        if version in seen:
            result.pop(version, None)
            continue
        seen.add(version)
        notes = row.get("description")
        if notes is None:
            result[version] = None
        elif isinstance(notes, str):
            try:
                size = len(notes.encode("utf-8"))
            except UnicodeEncodeError:
                continue
            if size <= MAX_RESEAM_NOTES_BYTES:
                result[version] = notes if notes.strip() else None
    return result


def reseam_release_notes(document: object, tag: str) -> str | None:
    """Do not substitute another version from the history embedded in patches.json."""
    return _notes_by_version(document).get(tag.removeprefix("v"))


async def _fetch_reseam_metadata(
    client, repository: str, asset: str, root, *, defer_attachment=None,
):
    """Stream with a hard byte/time budget; never forward host credentials on redirects."""
    origin = _attachment_origin(repository)
    if release_origin(asset) != origin:
        return {}, None
    headers = auth_headers(repository, root)
    current = asset
    async with asyncio.timeout(45):
        for _ in range(4):
            current_origin = release_origin(current)
            async with client.stream(
                "GET", current,
                headers=headers if current_origin == origin else {},
                follow_redirects=False
            ) as response:
                if defer_attachment and defer_attachment(current_origin, response):
                    return {}, None
                if response.is_redirect:
                    next_url = urljoin(current, response.headers.get("Location", ""))
                    try:
                        destination = release_origin(next_url)
                    except ValueError:
                        return {}, None
                    scheme, host, port = destination
                    trusted_cdn = (
                        origin[1] == "github.com" and host in {
                            "release-assets.githubusercontent.com", "objects.githubusercontent.com"
                        }
                    ) or (
                        origin[1] == "gitlab.com" and host == "storage.googleapis.com"
                    )
                    if (
                        scheme != "https"
                        or urlsplit(next_url).fragment
                        or (destination != origin and (not trusted_cdn or port != 443))
                        or next_url == current
                        or (defer_attachment and defer_attachment(destination))
                    ):
                        return {}, None
                    current = next_url
                    continue
                response.raise_for_status()
                if response.status_code != 200:
                    return {}, None
                length = response.headers.get("Content-Length", "")
                if length.isdecimal() and int(length) > MAX_RESEAM_JSON_BYTES:
                    return {}, None
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > MAX_RESEAM_JSON_BYTES:
                        return {}, None
                    data.extend(chunk)
                try:
                    document = json.loads(data.decode("utf-8-sig"))
                except (ValueError, RecursionError):
                    return {}, None
                return _notes_by_version(document), hashlib.sha256(data).hexdigest()
    return {}, None


async def fetch_reseam_release_notes(client, repository: str, asset: str, tag: str, root):
    """Return release notes, or None when the asset has no usable notes."""
    notes, _ = await _fetch_reseam_metadata(client, repository, asset, root)
    return notes.get(tag.removeprefix("v"))


def reseam_notes_for_tag(release: Mapping) -> dict:
    notes = release.get("_reseam_notes")
    tag = release.get("tag_name")
    if isinstance(tag, str) and isinstance(notes, dict) and notes.get("tag") == tag:
        return notes
    return {}


def publisher_release_notes(release: Mapping) -> str | None:
    """Use hosting-platform release notes when no Reseam-native description exists."""
    for key in ("body", "description"):
        notes = release.get(key)
        if isinstance(notes, str) and notes.strip():
            return notes
    return None


async def enrich_reseam_releases(
    client, root, release_sets: dict, *, prioritized: set[tuple[str, str]] | None = None,
    defer_attachment=None,
) -> None:
    """Fetch only missing, uncached Reseam notes, with a run-wide request budget."""
    archive_path = root / "internal/cache/history/archive.json"
    try:
        archive = json.loads(archive_path.read_text(encoding="utf-8"))
        previous = archive["releases"]
    except (OSError, ValueError, KeyError, TypeError):
        previous = {}
    try:
        from scripts.release_archive import ArchiveReleaseIds
        from scripts.release_history import timestamp_rank
    except ModuleNotFoundError:
        from release_archive import ArchiveReleaseIds
        from release_history import timestamp_rank

    release_ids = ArchiveReleaseIds(previous)
    releases_by_asset = {}
    requests = {}
    selected_channels = prioritized or set()
    retry_cutoff = (datetime.now(UTC) - FAILED_RETRY_DELAY).timestamp()
    for repository, releases in release_sets.items():
        for release, identity in release_ids.identify(repository, releases):
            # Release API pages can come from a prior run's on-disk cache.
            # Never let stale enrichment reset a retry cooldown or override history.
            release.pop("_reseam_notes", None)
            tag = release.get("tag_name")
            if not isinstance(tag, str):
                continue
            asset = reseam_metadata_asset(repository, release)
            if not asset:
                continue
            revision, checksum = _reseam_asset_identity(release, asset)
            old = previous.get(identity, {})
            if (
                old.get("tag") != tag or old.get("reseam_metadata_url") != asset
                or old.get("reseam_metadata_revision") != revision
            ):
                old = {}  # A changed tag or attachment needs its own first lookup.
            if old.get("reseam_metadata_checked"):
                release["_reseam_notes"] = {
                    "tag": tag, "url": asset, "revision": revision,
                    "description": old.get("reseam_metadata_description"),
                }
            last_attempt = timestamp_rank(old.get("reseam_metadata_attempted_at"))
            due = not old.get("reseam_metadata_checked") and last_attempt <= retry_cutoff
            releases_by_asset.setdefault(asset, []).append((release, tag, revision, checksum, due))
            if not due:
                continue
            published = release.get("published_at") or release.get("released_at") or release.get(
                "created_at"
            )
            # Unchecked attachments sort first, then the least recently attempted retries.
            priority = (last_attempt, (repository, tag) not in selected_channels,
                        -timestamp_rank(published))
            if asset not in requests or priority < requests[asset][0]:
                requests[asset] = priority, repository

    remaining = MAX_RESEAM_DOWNLOADS_PER_RUN
    for asset in sorted(requests, key=lambda url: requests[url][0]):
        if remaining <= 0:
            break
        # A deferred download consumes neither a slot nor a failed-attempt timestamp.
        if defer_attachment and defer_attachment(release_origin(asset)):
            continue
        remaining -= 1
        _, repository = requests[asset]
        try:
            notes, actual = await _fetch_reseam_metadata(
                client, repository, asset, root, defer_attachment=defer_attachment,
            )
        except (HTTPError, InvalidURL, OSError, TimeoutError, ValueError):
            notes, actual = {}, None
        for release, tag, revision, checksum, due in releases_by_asset[asset]:
            version = tag.removeprefix("v")
            verified = version in notes and (checksum is None or checksum == actual)
            if not due and not verified:
                continue  # Preserve a sibling's cached notes or existing retry time.
            release["_reseam_notes"] = {
                "tag": tag, "url": asset, "revision": revision,
                "description": notes[version] if verified else None, "verified": verified,
            }
