"""Release asset rules independently implemented from External Bundles behavior.

Reference: https://github.com/brosssh/revanced-external-bundles/blob/3a59398d667c83cd7033f859f3cb59237da92b3f/src/main/kotlin/me/brosssh/bundles/integrations/common/GitHostClient.kt
No upstream backend source is incorporated. See docs/source-attribution.md.
"""

import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

if __package__:
    from .extraction_policy import INVENTORY_RETIREMENT_PENDING, publishable_json
else:
    from extraction_policy import INVENTORY_RETIREMENT_PENDING, publishable_json

BUNDLE_TYPES = {
    ".rvp": "ReVanced:v22",
    ".mpp": "Morphe:V1",
    ".jar": "ReVanced:v21",
    ".reseam": "Reseam",
}


def canonical_bundle_type(value):
    # Read old snapshots/caches without rewriting their immutable bytes.
    if not isinstance(value, str):
        return None
    # Version suffixes describe the publisher format, not a separate parser family.
    if re.fullmatch(r"(?:Reseam|ReSeam|Morphe):[A-Za-z0-9._-]+", value):
        return "Morphe:V1" if value.startswith("Morphe:") else "Reseam"
    return {
        "ReVanced:V3": "ReVanced:v21",
        "ReVanced:V4": "ReVanced:v22",
        "ReSeam": "Reseam",
    }.get(value, value)


def artifact_identity(record):
    patches = record.get("patches")
    if "download_url" not in record and isinstance(patches, dict):
        return patches.get("version"), patches.get("url")
    return record.get("version"), record.get("download_url")


def cached_bundle_family(raw, download):
    declared = raw.get("bundle_type")
    if declared not in (None, ""):
        return canonical_bundle_type(declared)
    if "download_url" not in raw:
        return "ReVanced:v21"
    path = unquote(urlsplit(download).path).lower()
    if path.endswith(".mpp"):
        return "Morphe:V1"
    if path.endswith(".reseam"):
        return "Reseam"
    return "ReVanced:v22"


def extraction_matches_asset(record, version, download_url, family):
    if record.get("version") != version or record.get("download_url") != download_url:
        return False
    recorded_family = record.get("bundle_type")
    if recorded_family in (None, ""):
        return True  # Early extraction records did not store a bundle family.
    return isinstance(recorded_family, str) and canonical_bundle_type(recorded_family) == family


def migrate_bundle_types(history):
    for item in history.values():
        bundle = item["bundle"]
        bundle["bundle_type"] = canonical_bundle_type(bundle.get("bundle_type"))
    return history


def release_assets(release, *, strict_urls=False):
    assets = release.get("assets", [])
    if isinstance(assets, Mapping):
        assets = assets.get("links")
    if not isinstance(assets, list):
        if strict_urls:
            raise ValueError("Release asset links must be a list")
        return []
    result = []
    for asset in assets:
        if not isinstance(asset, Mapping):
            if strict_urls:
                raise ValueError("Release asset must be an object")
            continue
        url = asset.get("browser_download_url") or asset.get("direct_asset_url") or asset.get("url")
        if not isinstance(url, str):
            if strict_urls:
                raise ValueError("Release asset has no download URL")
            continue
        try:
            parsed = urlsplit(url)
            web_url = parsed.scheme in {"http", "https"}
            if web_url:
                # urllib validates a port's syntax and range only when it is accessed.
                _ = parsed.port
        except ValueError:
            if strict_urls:
                raise
            continue
        if strict_urls and (not parsed.scheme or (web_url and not parsed.hostname)):
            raise ValueError("Release asset URL must be absolute")
        if web_url and parsed.hostname and parsed.username is None:
            checksum = asset.get("digest")
            if strict_urls and checksum is not None and not isinstance(checksum, str):
                raise ValueError("Release asset digest must be a string")
            result.append(
                {
                    "url": url,
                    "name": str(asset.get("name") or ""),
                    "provider_digest": checksum,
                }
            )
    return result


def _url_filename(asset):
    return unquote(urlsplit(asset["url"]).path.rsplit("/", 1)[-1])


def _declared_filename(asset):
    return asset.get("name", "").split("?", 1)[0].split("#", 1)[0].rsplit("/", 1)[-1]


def asset_extension(asset):
    """A concrete URL suffix wins over a host's human-readable asset title."""
    filename = _url_filename(asset)
    extension = PurePosixPath(filename).suffix.lower()
    if extension or ("." in filename[1:] and not filename.endswith(".")):
        return extension
    return PurePosixPath(_declared_filename(asset)).suffix.lower()


def auxiliary_bundle(asset):
    """Source, documentation and test archives are not runnable patch bundles."""
    filename = _url_filename(asset)
    extension = PurePosixPath(filename).suffix.lower()
    names = [filename] if extension else []
    declared = _declared_filename(asset)
    if not extension or PurePosixPath(declared).suffix.lower() == extension:
        names.append(declared)
    return any(
        re.search(
            r"(?:^|[-_.])(?:sources?|javadoc|docs?|tests?|test-fixtures)$",
            PurePosixPath(name).stem,
            re.IGNORECASE,
        )
        for name in names
    )


def cached_bundle_issue(raw):
    """Classify cached artifact fields using the catalog's availability reasons."""
    if not publishable_json(raw):
        return "invalid_bundle"
    provider_digest = raw.get("provider_digest")
    if provider_digest is not None and not isinstance(provider_digest, str):
        return "invalid_bundle"
    version, download = artifact_identity(raw)
    for field in (version, download):
        if field is not None and not isinstance(field, str):
            return "invalid_bundle"
        value = (field or "").strip()
        if not value or value.startswith("N/A") or value.casefold() == "n/a":
            return "no_release"
    try:
        parsed = urlsplit(download)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None):
            return "invalid_bundle"
        _ = parsed.port  # Access validates the port, just as in release discovery.
        return "non_runtime_asset" if auxiliary_bundle({"url": download}) else None
    except ValueError:
        return "invalid_bundle"


def choose_patch_bundle(assets):
    """Prefer the first runnable explicit bundle in provider order, then a JAR."""
    jar = None
    for asset in assets:
        extension = asset_extension(asset)
        if extension in {".rvp", ".mpp", ".reseam"} and not auxiliary_bundle(asset):
            return asset
        if extension == ".jar" and jar is None and not auxiliary_bundle(asset):
            jar = asset
    return jar


def _normalize_path_escape(match):
    char = chr(int(match[0][1:], 16))
    if char.isascii() and (char.isalnum() or char in "-._~"):
        return char
    # Reserved bytes such as %2F must stay distinct from literal path delimiters.
    return match[0].upper()


def _resource(url):
    parsed = urlsplit(url)
    path = re.sub(r"%[0-9a-fA-F]{2}", _normalize_path_escape, parsed.path)
    authority = parsed.netloc.lower()
    if (parsed.scheme, parsed.port) in (("https", 443), ("http", 80)):
        authority = authority.rsplit(":", 1)[0]
    return parsed.scheme, authority, path


def _filename(asset):
    filename = _url_filename(asset)
    if PurePosixPath(filename).suffix:
        return filename
    return _declared_filename(asset) or filename


_VERSIONED_STEM = re.compile(r"(?:^v|[-_]v?)(\d+(?:\.\d+)*(?:[-+][a-z0-9][a-z0-9.+-]*)?)$")


def _signed_filename(signature):
    name = _filename(signature).lower().removesuffix(".asc")
    declared = _declared_filename(signature).lower()
    suffix = PurePosixPath(name).suffix
    # A versioned URL identifies the release even when its display name disagrees.
    if _VERSIONED_STEM.search(name):
        return name
    if declared.endswith(".asc") and (not suffix or suffix[1:].isdecimal()):
        return declared.removesuffix(".asc")
    return name


def artifact_signature(download, assets, *, paired_by_provider=False):
    """Match a detached signature to the selected patch bundle or integrations APK."""
    normalized = []
    signatures = []
    selected = selected_extension = None
    candidates = 0
    for item in assets:
        if isinstance(item, str):
            item = {"url": item, "name": ""}
        extension = asset_extension(item)
        normalized.append(item)
        if extension == ".asc":
            signatures.append(item)
        elif extension == ".apk" or (extension in BUNDLE_TYPES and not auxiliary_bundle(item)):
            candidates += 1
            if selected is None and item["url"] == download:
                selected, selected_extension = item, extension
    if selected is None:
        return None
    if paired_by_provider and len(normalized) == 2 and len(signatures) == 1:
        # The provider supplied this pair in separate download and signature fields.
        return signatures[0]["url"]
    parsed = urlsplit(download)
    if PurePosixPath(unquote(parsed.path)).suffix.lower() == selected_extension:
        exact = parsed._replace(path=parsed.path + ".asc").geturl()
        matches = [item for item in signatures if item["url"] == exact]
        if matches:
            return matches[0]["url"] if len(matches) == 1 else None
        path = _resource(download)
        expected = (*path[:2], path[2] + ".asc")
        matches = [item for item in signatures if _resource(item["url"]) == expected]
        same_query = [item for item in matches if urlsplit(item["url"]).query == parsed.query]
        if same_query:
            return same_query[0]["url"] if len(same_query) == 1 else None
        if matches:
            # A query can select a sibling attachment, including a non-runnable sources JAR.
            unique_path = sum(_resource(item["url"]) == path for item in normalized) == 1
            return matches[0]["url"] if len(matches) == 1 and unique_path else None
    filename = _filename(selected).lower()
    names = {filename}
    declared = _declared_filename(selected).lower()
    if declared != filename and PurePosixPath(declared).suffix == selected_extension:
        path_version = _VERSIONED_STEM.search(PurePosixPath(filename).stem)
        label_version = _VERSIONED_STEM.search(PurePosixPath(declared).stem)
        if not (path_version and label_version) or path_version[1] == label_version[1]:
            names.add(declared)
    matches = [item for item in signatures if _signed_filename(item) in names]
    full_name_match = bool(matches)
    if not matches:
        stems = {PurePosixPath(name).stem for name in names}
        # A signature naming a runnable file in full belongs to that file.
        stems = {
            stem for stem in stems if PurePosixPath(stem).suffix not in (*BUNDLE_TYPES, ".apk")
        }
        matches = [item for item in signatures if _signed_filename(item) in stems]
    if len(matches) == 1:
        signature = matches[0]
    elif not matches and candidates == 1 and len(signatures) == 1:
        signature = signatures[0]
        signed_name = _signed_filename(signature)
        if PurePosixPath(signed_name).suffix or _VERSIONED_STEM.search(signed_name):
            return None
    else:
        return None
    signed_names = {_signed_filename(signature)}
    storage_name = _url_filename(signature).lower()
    if storage_name.endswith(".asc"):
        signed_names.add(storage_name.removesuffix(".asc"))
    signature_ids = {id(item) for item in signatures} if not full_name_match else set()
    for item in normalized:
        if item is selected or item is signature:
            continue
        other_names = {_url_filename(item).lower(), _declared_filename(item).lower()}
        if not full_name_match and id(item) not in signature_ids:
            other_names |= {PurePosixPath(name).stem for name in other_names}
        if signed_names.intersection(other_names):
            return None
    return signature["url"]


def release_page_url(release):
    html_url = release.get("html_url")
    if isinstance(html_url, str) and html_url:
        return html_url
    links = release.get("_links")
    if isinstance(links, Mapping):
        self_url = links.get("self")
        if isinstance(self_url, str):
            return self_url
    return None


def release_date(release):
    """Match each provider's release timestamp semantics."""
    if "released_at" in release:  # GitLab
        return release.get("released_at") or release.get("created_at")
    return release.get("created_at") or release.get("published_at")


def valid_file_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value) is not None


def observed_file_hash(file_hash, provider_digest, extraction_status, recorded_digest):
    """Neither rejected bytes nor the owner of a retiring list identify the new artifact."""
    if extraction_status in ("artifact_digest_mismatch", INVENTORY_RETIREMENT_PENDING):
        return None
    if not valid_file_hash(file_hash):
        return None
    return file_hash if digest_matches(provider_digest, file_hash, recorded_digest) else None


def catalog_file_hash(bundle):
    provider_digest = bundle.get("provider_digest")
    # Preserve observations from catalog rows that predate the separate extraction digest field.
    recorded_digest = bundle.get("extracted_provider_digest", provider_digest)
    return observed_file_hash(
        bundle.get("file_hash"), provider_digest, bundle.get("extraction_status"), recorded_digest
    )


def sha256_value(value):
    if not isinstance(value, str):
        return None
    value = value.strip().lower().removeprefix("sha256:")
    return value if re.fullmatch(r"[a-f0-9]{64}", value) else None


def provider_confirms_hash(provider_digest, file_hash):
    return isinstance(file_hash, str) and sha256_value(provider_digest) == file_hash.lower()


def provider_digest_key(value):
    """Compare recognized SHA-256 formats while preserving opaque provider identifiers."""
    if isinstance(value, str) and not value.strip():
        return None
    return sha256_value(value) or value


def same_provider_digest(left, right):
    return left == right or provider_digest_key(left) == provider_digest_key(right)


def digest_matches(expected, actual, recorded=None):
    """Only a provider SHA-256 can be compared with our binary SHA-256."""
    if not isinstance(expected, str):
        return expected is None
    if not expected.strip():
        return True
    value = sha256_value(expected)
    if value is None:
        return expected == recorded
    return isinstance(actual, str) and value == actual.lower()


def bundle_artifact_changed(previous, current):
    """Decide whether retained patches belong to the artifact now using this bundle ID."""
    family = canonical_bundle_type(previous.get("bundle_type"))
    if family and family != canonical_bundle_type(current.get("bundle_type")):
        return True

    old_digest = provider_digest_key(previous.get("provider_digest"))
    new_digest = provider_digest_key(current.get("provider_digest"))
    old_observation = catalog_file_hash(previous)
    new_observation = catalog_file_hash(current)
    old_hash = old_digest if valid_file_hash(old_digest) else old_observation
    new_hash = new_digest if valid_file_hash(new_digest) else new_observation
    if old_digest and new_digest and old_digest != new_digest:
        # An opaque provider revision can change even when a fresh download is identical.
        observed_revision = provider_digest_key(current.get("extracted_provider_digest"))
        same_bytes = (
            observed_revision == new_digest and provider_confirms_hash(old_hash, new_observation)
        )
        if not same_bytes and not provider_confirms_hash(new_digest, old_hash):
            return True
    if old_hash is not None and new_hash is not None:
        return old_hash.lower() != new_hash.lower()
    # An interrupted retirement has no replacement hash yet. Reusing the prior
    # D1 rows here would put the superseded inventory back in the catalog.
    if (
        current.get("extraction_status") == INVENTORY_RETIREMENT_PENDING
        or current.get("inventory_retirement_pending") is True
    ):
        return True
    old_url = previous.get("download_url")
    new_url = current.get("download_url")
    return bool(old_url and new_url and old_url != new_url)


def matches_verified_artifact(verified, observed):
    # A failed download may leave no new hash. In that case only a publisher
    # SHA-256 matching a previously verified download can establish identity.
    checksum = catalog_file_hash(verified)
    current = catalog_file_hash(observed)
    if (
        observed.get("metadata_status") == "missing" and observed.get("file_hash") is None
        and observed.get("extraction_status") != "artifact_digest_mismatch"
    ):
        current = observed.get("provider_digest")
    return (
        verified.get("metadata_status") == "verified"
        and verified.get("patch_list_available") is not False
        and provider_confirms_hash(current, checksum)
        and not bundle_artifact_changed(verified, observed)
    )


def can_recover_inventory(verified, observed):
    return (
        observed.get("metadata_status") == "missing"
        and not observed.get("patch_list_available")
        and matches_verified_artifact(verified, observed)
    )
