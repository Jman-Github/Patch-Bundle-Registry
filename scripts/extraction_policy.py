"""Patch inventory validation and parser revision shared by catalog and runtime checks."""

import hashlib
import json


def parser_revision(root):
    directory = root / "bundle-parser/src/main"
    paths = sorted(
        (p for p in directory.rglob("*") if p.suffix in {".kt", ".java"} and p.is_file()),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    script = root / "scripts/reseam_legacy.py"
    if script.is_file():
        paths.append(script)
    content = b"".join(
        path.relative_to(root).as_posix().encode() + b"\0"
        + path.read_bytes().replace(b"\r\n", b"\n") for path in paths
    )
    return hashlib.sha256(content).hexdigest()


def publishable_json(value):
    # The decoder accepts lone surrogates and non-finite floats, including numeric overflow.
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        return False
    return True


def valid_extraction_record(value):
    return isinstance(value, dict) and publishable_json(value)


def _valid_versions(versions):
    return (
        versions is None or isinstance(versions, str)
        or (isinstance(versions, list) and all(type(v) in (str, int, float) for v in versions))
    )


def _valid_compatibility(packages):
    if packages is None:
        return True
    if isinstance(packages, dict):
        return all(_valid_versions(versions) for versions in packages.values())
    return isinstance(packages, list) and all(
        isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"].strip()
        and _valid_versions(entry.get("versions"))
        for entry in packages
    )


def _valid_patch_entries(patches):
    return isinstance(patches, list) and all(
        isinstance(patch, dict)
        and isinstance(patch.get("name"), str | None)
        and isinstance(patch.get("description"), str | None)
        and _valid_compatibility(patch.get("compatiblePackages"))
        for patch in patches
    )


def valid_patch_list(value):
    if not isinstance(value, dict):
        return False
    patches = value.get("patches")
    version = value.get("version")
    return (
        ((isinstance(version, str) and bool(version)) or (version is None and bool(patches)))
        and _valid_patch_entries(patches)
        and publishable_json(value)
    )


def is_internal_patch(patch):
    """Check if a patch is an internal dependency patch excluded from the public catalog."""
    if not isinstance(patch, dict):
        return False
    return patch.get("loader_excluded") is True or patch.get("hidden") is True


def patch_completeness_current(family, patch_count, version, patches=()):
    # Re-extract mixed Morphe inventories to establish the public loader's selection.
    unnamed = family == "Morphe:V1" and any(
        not (patch.get("name") or "").strip() for patch in patches
    )
    required = 1 if family == "Reseam" else 4 if unnamed else 2 if patch_count == 0 else 0
    public_name_missing = family == "Morphe:V1" and any(
        not (patch.get("name") or "").strip() and patch.get("loader_excluded") is not True
        for patch in patches
    )
    return not public_name_missing and type(version) is int and version >= required


def history_patch_inventory(item):
    """Return the original patch order, or None if the snapshot cannot reconstruct it."""
    public = item.get("patches")
    helpers = item.get("internal_patches", [])
    if not _valid_patch_entries(public) or not _valid_patch_entries(helpers):
        return None
    bundle = item.get("bundle", {})
    if not publishable_json((
        bundle.get("patch_metadata_version"), bundle.get("patch_metadata_schema_version"),
        public, helpers,
    )):
        return None
    positions = item.get("patch_positions")
    if positions is None:
        return public + helpers
    size = len(public) + len(helpers)
    if (
        not isinstance(positions, list)
        or len(positions) != len(public)
        or any(type(position) is not int or not 0 <= position < size for position in positions)
        or len(set(positions)) != len(positions)
    ):
        return None
    indexed = dict(zip(positions, public, strict=True))
    remaining = iter(helpers)
    return [
        indexed[position] if position in indexed else next(remaining) for position in range(size)
    ]
