"""Release page checkpoints shared by discovery and source cleanup."""

import hashlib
import json


def checkpoint_paths(aggregate):
    # Individual pages override the older aggregate only when their entries are usable.
    return [aggregate, *sorted((aggregate.parent / "release-pages").glob("*.json"))]


def _page_checksum(url, page):
    body = json.dumps([url, page], sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(body).hexdigest()


def encode_page_entries(rows):
    """Persist the page and its continuation separately from the integrity checksum."""
    return {
        url: {"format_version": 4, "page": page, "sha256": _page_checksum(url, page)}
        for url, page in rows.items()
    }


def valid_page_entries(rows):
    if not isinstance(rows, dict):
        return
    for url, entry in rows.items():
        if not isinstance(entry, dict):
            continue
        if "page" in entry:
            page = entry["page"]
            if not isinstance(page, dict) or not isinstance(entry.get("sha256"), str):
                continue
            try:
                if entry["sha256"] != _page_checksum(url, page):
                    continue
            except (ValueError, RecursionError):
                continue
            # Older writers did not bind the ETag to the final URL after redirects.
            version = entry.get("format_version")
            bound_url = (
                version in (3, 4) and isinstance(page.get("response_url"), str)
                and bool(page["response_url"])
            )
            # Version 3 retained the final URL but omitted the provider's page-range signal.
            reusable = bound_url and version == 4
        else:
            page = entry  # Older aggregate and per-page checkpoints used the bare page.
            bound_url = reusable = False
        if (
            isinstance(page.get("etag"), str)
            and isinstance(page.get("releases"), list)
            and all(isinstance(release, dict) for release in page["releases"])
        ):
            if not reusable:
                page = {**page, "etag": ""}
                if not bound_url:
                    page.pop("response_url", None)
            yield url, page
