"""Patch inventory validation and parser revision shared by catalog and runtime checks."""

import hashlib
import json

INVENTORY_RETIREMENT_PENDING = "inventory_retirement_pending"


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


def is_internal_patch(patch, family=None):
    """Keep unclassified legacy Morphe exports private until the loader verifies them."""
    if not isinstance(patch, dict):
        return False
    if family == "Morphe:V1" and not str(patch.get("name") or "").strip():
        return True
    return patch.get("loader_excluded") is True or patch.get("hidden") is True


_PRIMITIVE_ARRAY_TYPES = {
    "kotlin.BooleanArray", "kotlin.ByteArray", "kotlin.CharArray", "kotlin.DoubleArray",
    "kotlin.FloatArray", "kotlin.IntArray", "kotlin.LongArray", "kotlin.ShortArray",
}


def _shadowed_reseam_default(option):
    # A null active getter let an inactive getter supply a value of another type.
    kind = option.get("type")
    if option.get("default") is None:
        return False
    value_type = type(option["default"])
    if kind in ("string", "path"):
        return value_type is not str
    if kind in ("bool", "boolean"):
        return value_type is not bool
    if kind in ("int", "integer", "long"):
        return value_type is not int
    if kind in ("float", "double", "number"):
        return value_type is not float
    return kind == "string_list" and value_type is not list


def _legacy_option_metadata(family, patches, runtime):
    morphe = family == "Morphe:V1"
    reseam = family == "Reseam" and runtime == "builtin:reseam-jvm-inspector:1"
    if not morphe and not reseam and family not in ("ReVanced:v21", "ReVanced:v22"):
        return False
    # Patcher 21.1 copies key into name. Patcher 22 uses name alone for the same .rvp format.
    name_aliases_key = (
        family == "ReVanced:v22" and runtime == "app.revanced:revanced-patcher:21.1.0-dev.5"
    )
    for patch in patches:
        options = patch.get("options")
        if not isinstance(options, list):
            continue
        for option in options:
            if not isinstance(option, dict):
                continue
            if reseam:
                if _shadowed_reseam_default(option):
                    return True
                continue
            name = option.get("name")
            if not morphe and isinstance(name, str):
                if not name.strip():
                    return True
                if name_aliases_key and "key" not in option and "title" not in option:
                    return True
            kind = str(option.get("type")).removesuffix("?")
            collection = morphe and kind.startswith(("kotlin.collections.", "kotlin.Array<"))
            if not collection and kind not in _PRIMITIVE_ARRAY_TYPES:
                continue
            if isinstance(option.get("default"), str):
                return True
            choices = option.get("values")
            if isinstance(choices, dict) and any(isinstance(v, str) for v in choices.values()):
                return True
    return False


def patch_completeness_current(family, patch_count, version, patches=(), runtime=None):
    # Only the affected legacy options need re-extraction, not every verified artifact.
    if type(version) is not int or (
        version < 5 and _legacy_option_metadata(family, patches, runtime)
    ):
        return False
    # Re-extract mixed Morphe inventories to establish the public loader's selection.
    unnamed = family == "Morphe:V1" and any(
        not (patch.get("name") or "").strip() for patch in patches
    )
    required = 1 if family == "Reseam" else 4 if unnamed else 2 if patch_count == 0 else 0
    public_name_missing = family == "Morphe:V1" and any(
        not (patch.get("name") or "").strip() and patch.get("loader_excluded") is not True
        for patch in patches
    )
    return not public_name_missing and version >= required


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
