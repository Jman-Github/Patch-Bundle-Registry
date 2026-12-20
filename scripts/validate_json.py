"""
Validate generated JSON bundle artifacts against the repository schemas.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path

from jsonschema import Draft202012Validator, SchemaError
from jsonschema.protocols import Validator

ROOT = Path(__file__).resolve().parents[1]
BUNDLE_DIR = ROOT / "internal/cache/bundles"
SCHEMA_DIR = ROOT / "schemas"

BUNDLE_SCHEMA = json.loads((SCHEMA_DIR / "patch_bundle.schema.json").read_text(encoding="utf-8"))
PATCH_LIST_SCHEMA = json.loads((SCHEMA_DIR / "patch_list.schema.json").read_text(encoding="utf-8"))

BUNDLE_VALIDATOR = Draft202012Validator(BUNDLE_SCHEMA)
PATCH_LIST_VALIDATOR = Draft202012Validator(PATCH_LIST_SCHEMA)


def _discover_targets(paths: Iterable[Path] | None) -> list[Path]:
    if paths:
        return [p for p in paths if p.suffix == ".json" and p.is_file()]

    return sorted([*BUNDLE_DIR.rglob("*.json"), *(ROOT / "internal/cache/history").rglob("*.json")])


def _pick_validator(path: Path) -> Validator | None:
    name = path.name
    if name.endswith("-patches-bundle.json"):
        return BUNDLE_VALIDATOR
    if name.endswith("-patches-list.json"):
        return PATCH_LIST_VALIDATOR
    return None


def _check_schemas() -> list[str]:
    # Fresh checkouts have no cached artifacts. Exercise both bundle layouts and
    # both package encodings, plus one invalid control for each schema.
    url = "https://example.test/patches.rvp"
    cases = [
        (
            "patch_bundle",
            BUNDLE_SCHEMA,
            [
                {"version": "v1", "download_url": url, "bundle_type": "ReVanced:v22"},
                {"patches": {"version": "v1", "url": url}, "integrations": None},
            ],
            {"version": "v1"},
        ),
        (
            "patch_list",
            PATCH_LIST_SCHEMA,
            [
                {"version": "v1", "patches": [{"compatiblePackages": {"org.demo": ["1"]}}]},
                {"version": None, "patches": [{"compatiblePackages": [{"name": "org.demo"}]}]},
            ],
            {"version": None, "patches": []},
        ),
    ]
    failures = []
    for name, schema, examples, invalid in cases:
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as exc:
            failures.append(f"{name}.schema.json: {exc.message}")
            continue
        validator = Draft202012Validator(schema)
        for index, example in enumerate(examples, 1):
            for error in validator.iter_errors(example):
                failures.append(f"{name} fixture {index}: {error.message}")
        if validator.is_valid(invalid):
            failures.append(f"{name} accepted an invalid fixture")
    return failures


def _validate(path: Path, validator: Validator) -> list[str]:
    rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [f"{rel}: invalid JSON: {exc}"]

    errors: list[str] = []
    for error in validator.iter_errors(payload):
        location = " -> ".join(map(str, error.absolute_path)) or "<root>"
        errors.append(f"{rel}: {location}: {error.message}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate JSON bundle artifacts.")
    parser.add_argument("paths", nargs="*", type=Path, help="Optional JSON files to validate.")
    args = parser.parse_args()

    failures = _check_schemas()
    if not failures:
        print("Validated 2 schemas and their fixtures.")
        targets = _discover_targets(args.paths)
        checked = 0
        for target in targets:
            validator = _pick_validator(target)
            if validator is not None:
                checked += 1
                failures.extend(_validate(target, validator))
        skipped = len(targets) - checked
        print(f"Checked {checked} artifact(s); skipped {skipped} unrelated JSON file(s).")

    if failures:
        print("Validation failed:")
        for failure in failures:
            print(f"  - {failure}")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
