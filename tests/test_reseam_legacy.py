import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts.reseam_legacy import inspect_manifest


def container(tmp_path, *, payload=b"jar", format_version=1, expected=None):
    expected = expected or hashlib.sha256(payload).hexdigest()
    manifest = (
        '[bundle]\nname = "historical"\nauthor = "Example"\n'
        f'description = "Old patches"\nformat_version = {format_version}\n'
        f'[files]\n"patches.jar" = "{expected}"\n'
    ).encode()
    path = tmp_path / "bundle.reseam"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.toml", manifest)
        archive.writestr("manifest.pubkey", b"k" * 32)
        archive.writestr("manifest.sig", b"s" * 64)
        archive.writestr("patches.jar", payload)
    return path


def run_reader(path):
    # The interpreter and script are fixed. Only the local test fixture varies.
    return subprocess.run(  # noqa: S603
        [sys.executable, Path(__file__).parents[1] / "scripts/reseam_legacy.py", path],
        capture_output=True, text=True, timeout=10,
    )


def test_reader_distinguishes_rejected_container_from_missing_file(tmp_path):
    path = container(tmp_path, expected="a" * 64)
    rejected = run_reader(path)
    assert rejected.returncode == 2
    assert json.loads(rejected.stdout) == {"failure_kind": "invalid_container"}
    path.unlink()
    missing = run_reader(path)
    assert missing.returncode != 0
    assert not missing.stdout


@pytest.mark.parametrize("entry", ["manifest.toml", "patches.jar"])
@pytest.mark.parametrize("field,value", [("flags", 1), ("compression", 99)])
def test_reader_rejects_unsupported_zip_entries(tmp_path, entry, field, value):
    path = container(tmp_path)
    data = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as archive:
        local = archive.getinfo(entry).header_offset
    central = data.index(entry.encode(), data.index(b"PK\x01\x02")) - 46
    assert data[central:central + 4] == b"PK\x01\x02"
    for offset in (local + 6, central + 8):
        data[offset + (2 if field == "compression" else 0)] = value
    path.write_bytes(data)
    rejected = run_reader(path)
    assert rejected.returncode == 2, rejected.stderr
    assert json.loads(rejected.stdout) == {"failure_kind": "invalid_container"}


def test_container_reader_preserves_signed_manifest_and_publisher(tmp_path):
    path = container(tmp_path)
    result = inspect_manifest(path)
    assert result["publisher"] == {
        "name": "historical", "author": "Example", "description": "Old patches",
        "public_key": (b"k" * 32).hex(),
    }
    assert result["jars"] == ["patches.jar"]
    assert result["manifest"] and result["signature"]


@pytest.mark.parametrize("changes", [
    {"expected": "a" * 64}, {"format_version": 2}, {"expected": "invalid"},
])
def test_container_reader_rejects_tampered_or_unsupported_inputs(tmp_path, changes):
    with pytest.raises(ValueError):
        inspect_manifest(container(tmp_path, **changes))


def test_duplicate_archive_members_cannot_replace_signed_payload(tmp_path):
    path = container(tmp_path)
    with zipfile.ZipFile(path, "a") as archive:
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("patches.jar", b"replacement")
    with pytest.raises(ValueError, match="archive entries"):
        inspect_manifest(path)


def test_container_budget_is_checked_before_loading_files(tmp_path, monkeypatch):
    import scripts.reseam_legacy as legacy

    path = container(tmp_path)
    monkeypatch.setattr(legacy, "MAX_CONTAINER_BYTES", 1)
    with pytest.raises(ValueError, match="extraction budget"):
        inspect_manifest(path)


@pytest.mark.parametrize(
    "bad_name",
    [
        "/patches.jar",
        "./patches.jar",
        "../patches.jar",
        "sub//patches.jar",
        "C:/patches.jar",
        r"sub\patches.jar",
    ],
)
def test_container_reader_rejects_unsafe_manifest_paths(tmp_path, bad_name):
    payload = b"jar"
    expected = hashlib.sha256(payload).hexdigest()
    escaped = bad_name.replace("\\", "\\\\")
    manifest = (
        '[bundle]\nname = "historical"\nauthor = "Example"\n'
        'description = "Old patches"\nformat_version = 1\n'
        f'[files]\n"{escaped}" = "{expected}"\n'
    ).encode()
    path = tmp_path / "unsafe.reseam"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.toml", manifest)
        archive.writestr("manifest.pubkey", b"k" * 32)
        archive.writestr("manifest.sig", b"s" * 64)
        archive.writestr(bad_name, payload)
    with pytest.raises(ValueError, match="Invalid Reseam file path"):
        inspect_manifest(path)
