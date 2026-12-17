"""Read the signed container metadata used by early JVM-based Reseam bundles."""

import base64
import hashlib
import json
import re
import sys
import tomllib
import zipfile
import zlib

MAX_CONTAINER_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
CHUNK_SIZE = 65536


def _open_entry(archive, name):
    try:
        entry = archive.getinfo(name)
    except KeyError as exc:
        raise ValueError(f"Missing Reseam archive entry: {name}") from exc
    if entry.flag_bits & 1:
        raise ValueError("Encrypted Reseam archive entry")
    return archive.open(entry)


def _read_bounded(archive, name, limit, budget):
    chunks = bytearray()
    with _open_entry(archive, name) as stream:
        while True:
            chunk = stream.read(CHUNK_SIZE)
            if not chunk:
                break
            chunks.extend(chunk)
            budget[0] += len(chunk)
            if len(chunks) > limit or budget[0] > MAX_CONTAINER_BYTES:
                raise ValueError("Reseam archive exceeds extraction budget")
    return bytes(chunks)


def _sha256_bounded(archive, name, budget):
    digest = hashlib.sha256()
    with _open_entry(archive, name) as stream:
        while True:
            chunk = stream.read(CHUNK_SIZE)
            if not chunk:
                break
            budget[0] += len(chunk)
            if budget[0] > MAX_CONTAINER_BYTES:
                raise ValueError("Reseam archive exceeds extraction budget")
            digest.update(chunk)
    return digest.hexdigest()


def inspect_manifest(path):
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) > 5000 or len({item.filename for item in entries}) != len(entries):
            raise ValueError("Invalid Reseam archive entries")
        if sum(max(item.file_size, 0) for item in entries) > MAX_CONTAINER_BYTES:
            raise ValueError("Reseam archive exceeds extraction budget")
        budget = [0]
        manifest = _read_bounded(archive, "manifest.toml", MAX_MANIFEST_BYTES, budget)
        document = tomllib.loads(manifest.decode("utf-8"))
        bundle = document["bundle"]
        if not isinstance(bundle, dict) or bundle.get("format_version") != 1:
            raise ValueError("Unsupported legacy Reseam container")
        publisher = {key: bundle[key] for key in ("name", "author", "description")}
        if not all(isinstance(value, str) for value in publisher.values()):
            raise ValueError("Invalid Reseam publisher metadata")
        key = _read_bounded(archive, "manifest.pubkey", 32, budget)
        signature = _read_bounded(archive, "manifest.sig", 64, budget)
        if len(key) != 32 or len(signature) != 64:
            raise ValueError("Invalid Reseam signing material")
        files = document["files"]
        if not isinstance(files, dict):
            raise ValueError("Invalid Reseam file manifest")
        for name, expected in files.items():
            if (
                not isinstance(name, str)
                or not name
                or "\\" in name
                or ":" in name
                or name.startswith("/")
                or any(part in ("", ".", "..") for part in name.split("/"))
            ):
                raise ValueError("Invalid Reseam file path")
            if not isinstance(expected, str) or not re.fullmatch("[a-fA-F0-9]{64}", expected):
                raise ValueError("Invalid Reseam file digest")
            if _sha256_bounded(archive, name, budget) != expected.lower():
                raise ValueError("Reseam file digest mismatch")
        jars = sorted(name for name in files if name.lower().endswith(".jar"))
        if not jars:
            raise ValueError("Legacy Reseam bundle has no JVM patches")
        publisher["public_key"] = key.hex()
        return {
            "publisher": publisher,
            "jars": jars,
            "manifest": base64.b64encode(manifest).decode(),
            "signature": base64.b64encode(signature).decode(),
        }


if __name__ == "__main__":
    path = sys.argv[1]
    try:
        header = inspect_manifest(path)
    except (ValueError, KeyError, zipfile.BadZipFile, NotImplementedError, EOFError, zlib.error):
        # Only a confirmed container error should pause this digest. A failed
        # launch, read error or crash must not look like a validation result.
        print(json.dumps({"failure_kind": "invalid_container"}))
        sys.exit(2)
    print(json.dumps(header))
