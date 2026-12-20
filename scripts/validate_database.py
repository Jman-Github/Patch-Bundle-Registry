"""Validate snapshot integrity, relationships, and extraction freshness."""

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def validate(root=ROOT):
    output = root / "database"
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["snapshot"] == "snapshots/" + manifest["generation"]
    reference = manifest.get("snapshot_ref")
    if reference is not None:
        assert isinstance(reference, str) and re.fullmatch(r"[a-f0-9]{40}", reference)
    snapshot = output / manifest["snapshot"]
    files = manifest["files"]

    def checked(name, *, utf8=True):
        assert ".." not in name and not name.startswith("/")
        assert name in files, name
        metadata = files[name]
        data = (snapshot / name).read_bytes()
        assert len(data) == metadata["bytes"], name
        assert hashlib.sha256(data).hexdigest() == metadata["sha256"], name
        return json.loads(data.decode("utf-8") if utf8 else data)

    sources = checked("sources.json")
    bundles = checked("bundles.json")
    source_ids = {source["id"] for source in sources}
    bundle_ids = {bundle["id"] for bundle in bundles}
    assert len(source_ids) == len(sources) == manifest["counts"]["sources"]
    assert len(bundle_ids) == len(bundles) == manifest["counts"]["bundles"]
    for bundle in bundles:
        assert bundle["source_id"] in source_ids
        if bundle["metadata_status"] == "verified":
            assert bundle["file_hash"] and not bundle["need_patches_update"]
            assert bundle["patch_metadata_version"] == bundle["version"]
        else:
            assert bundle["patch_count"] == 0
            if bundle.get("extraction_terminal"):
                assert not bundle["need_patches_update"]
                assert bundle["file_hash"] and bundle["patcher_failure_fingerprint"]
                assert bundle["patcher_failure_config_hash"]
            else:
                assert bundle["need_patches_update"]
    del sources, bundles
    index = checked("patch-index.json")
    validated = {"sources.json", "bundles.json", "patch-index.json"}
    count = 0
    for page in index["pages"]:
        assert page not in validated, page
        rows = checked(page)
        validated.add(page)
        count += len(rows)
        seen_bundles, seen_packages = set(), set()
        for row in rows:
            bundle = row["bundle_id"]
            assert bundle in bundle_ids
            assert row["source_id"] in source_ids
            if bundle not in seen_bundles:
                assert page in index["bundles"][bundle]
                seen_bundles.add(bundle)
            for package in row["packages"]:
                name = package["name"]
                if name not in seen_packages:
                    assert page in index["packages"][name]
                    seen_packages.add(name)
        del rows
    assert count == manifest["counts"]["patches"]
    del index, source_ids, bundle_ids
    for name in files:
        if name not in validated:
            checked(name, utf8=False)
    print(f"Validated catalog {manifest['generation']}: {count} patch records")
    return manifest


if __name__ == "__main__":
    validate()
