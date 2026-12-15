"""Persist safe, per-source refresh diagnostics for the Discord summary."""

import json
import re
from datetime import UTC, datetime

try:
    from scripts.catalog_records import encode
    from scripts.extraction_policy import (
        INVENTORY_RETIREMENT_PENDING,
        valid_extraction_record,
        valid_patch_list,
    )
    from scripts.git_hosts import normalize_source
    from scripts.history_files import read_index
except ModuleNotFoundError:
    from catalog_records import encode
    from extraction_policy import (
        INVENTORY_RETIREMENT_PENDING,
        valid_extraction_record,
        valid_patch_list,
    )
    from git_hosts import normalize_source
    from history_files import read_index


def read_issues(root):
    path = root / "internal/cache/refresh-issues.json"
    return json.loads(path.read_bytes()) if path.exists() else []


def record_issue(root, source, phase, error):
    rows = read_issues(root)
    row = {"source": normalize_source(source, root), "phase": phase, "error": error}
    existing = next(
        (
            existing
            for existing in rows
            if all(existing.get(key) == value for key, value in row.items())
        ),
        None,
    )
    if existing is None:
        existing = row
        rows.append(existing)
    existing["observed_at"] = datetime.now(UTC).isoformat()
    path = root / "internal/cache/refresh-issues.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(encode(rows))
    temporary.replace(path)


def extraction_cause(attempts):
    """Expose known diagnoses, never arbitrary worker output or URL contents."""
    causes = []
    for attempt in attempts:
        cause = attempt.get("cause")
        if not isinstance(cause, str):
            continue
        if cause == "No JVM patch classes":
            causes.append("No JVM patch classes; archive contains DEX or metadata only")
        elif attempt.get("status") == "runtime_missing_dependency":
            match = re.fullmatch(
                r"(?:[A-Za-z_$][A-Za-z0-9_$]* <- )*[A-Za-z_$][A-Za-z0-9_$]* "
                r"([A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)+)",
                cause,
            )
            if match:
                causes.append("Missing class " + match[1])
        elif cause in {"bundle_too_old", "bundle_too_new", "engine_too_old"}:
            causes.append(cause)
    return "; ".join(dict.fromkeys(causes))[:400]


def extraction_issues(root, started_at):
    try:
        from scripts.source_cleanup import configured_sources
    except ModuleNotFoundError:
        from source_cleanup import configured_sources
    configured, channels = configured_sources(root)
    started = datetime.fromisoformat(started_at)
    registry_path = root / "internal/cache/history/sources.json"
    registry = read_index(registry_path)
    sources = {}
    for alias, row in channels.items():
        base = re.sub(r"-(latest|stable|dev)$", "", alias)
        path = root / "internal/cache/bundles" / (base + "-patch-bundles")
        sources[path / (alias + "-extraction.json")] = row["patches"]
    for url in {row["patches"].lower() for row in registry.values()} - configured:
        try:
            canonical = normalize_source(url, root).lower()
        except ValueError:
            continue
        if canonical in configured:
            configured.add(url)
    for alias, row in registry.items():
        if row["patches"].lower() in configured:
            path = (root / row["cache_path"]).with_name(alias + "-extraction.json")
            if not path.resolve().is_relative_to((root / "internal/cache").resolve()):
                raise ValueError("Unsafe extraction issue path")
            sources[path] = row["patches"]
    for path, source in sources.items():
        try:
            status = json.loads(path.read_bytes())
        except (FileNotFoundError, ValueError, RecursionError):
            continue
        if not valid_extraction_record(status):
            continue
        try:
            attempted = datetime.fromisoformat(
                str(status.get("attempted_at")).replace("Z", "+00:00")
            )
            current = attempted >= started
        except (ValueError, TypeError):
            current = False
        if current and status.get("status") != "verified":
            count = status.get("fallback_patch_count")
            fallback = (
                status.get("status") != INVENTORY_RETIREMENT_PENDING
                and type(count) is int and 0 <= count <= 50000
            )
            if fallback:
                list_path = path.with_name(
                    path.name.replace("-extraction.json", "-patches-list.json")
                )
                try:
                    metadata = json.loads(list_path.read_text(encoding="utf-8"))
                    fallback = (
                        valid_patch_list(metadata)
                        and isinstance(status.get("version"), str)
                        and bool(status["version"].strip())
                        and metadata.get("version") == status["version"]
                        and len(metadata["patches"]) == count
                    )
                except (OSError, ValueError, RecursionError):
                    fallback = False
            attempts = status.get("runtime_attempts")
            attempts = (
                [attempt for attempt in attempts if isinstance(attempt, dict)]
                if isinstance(attempts, list) else []
            )
            record_issue(
                root,
                source,
                "Metadata fallback" if fallback else "Patch extraction",
                str(status.get("version") or "Unknown version")
                + ": "
                + (
                    f"{count} publisher patches available (unverified); binary extraction: "
                    if fallback else ""
                )
                + str(status.get("status") or "Extraction failed")
                + (
                    ": " + explanation
                    if (explanation := extraction_cause(attempts))
                    else ""
                )
                + (
                    " ("
                    + "; ".join(
                        dict.fromkeys(
                            str(attempt.get("runtime", "unknown"))
                            + ": "
                            + str(attempt.get("status", "failed"))
                            for attempt in attempts
                            if attempt.get("status") != "verified"
                        )
                    )[:600]
                    + ")"
                    if attempts and not fallback
                    else ""
                ),
            )
