"""Restrict expensive extraction without restricting full upstream inventory verification."""

import json
import os

if __package__:
    from .git_hosts import normalize_source
    from .history_files import atomic_write
    from .source_policy import exclusion_rules, extraction_inputs, source_channels
else:
    from git_hosts import normalize_source
    from history_files import atomic_write
    from source_policy import exclusion_rules, extraction_inputs, source_channels


def prepare_extraction(root):
    target = os.environ.get("CATALOG_SOURCE", "").strip()
    force = os.environ.get("CATALOG_FORCE") == "true"
    if not target and not force:
        return
    inventory = json.loads((root / "config/sources.json").read_bytes())
    channels = source_channels(inventory, root)
    # A configured repository name can also spell another repository's generated channel.
    configured = inventory.get(target) or channels.get(target)
    repository = configured.get("patches") if isinstance(configured, dict) else None
    if not repository and "://" in target:
        repository = target
    target_url = normalize_source(repository, root).lower() if repository else None
    selected, excluded = set(), set()
    for alias, base, url, path in extraction_inputs(root, channels):
        matches = url == target_url if target_url else target in (alias, base)
        if url is not None and (not target or matches):
            selected.add(path)
        else:
            excluded.add(path)
    if target and not selected:
        raise ValueError("Requested source is not configured")
    cache = (root / "internal/cache").resolve()
    policy = cache / "disabled-extraction.json"
    disabled = set(json.loads(policy.read_bytes()))
    disabled.update(exclusion_rules(excluded - selected, selected))
    atomic_write(policy, json.dumps(sorted(disabled)).encode())
    if force:
        for relative in selected:
            path = cache / relative
            folder = relative.rsplit("/", 1)[0]
            if relative in disabled or folder in disabled or path.parent.name in disabled:
                continue
            stem = path.name.removesuffix("-patches-bundle.json")
            proof = path.with_name(f"{stem}-extraction.json")
            if not proof.resolve().is_relative_to(cache):
                continue
            try:
                record = json.loads(proof.read_bytes())
                if not isinstance(record, dict) or record.get("force_pending") is True:
                    continue
                record["force_pending"] = True
                data = (json.dumps(record) + "\n").encode()
            except (FileNotFoundError, ValueError, RecursionError):
                continue  # Keep unreadable records for the extractor to handle.
            atomic_write(proof, data)
