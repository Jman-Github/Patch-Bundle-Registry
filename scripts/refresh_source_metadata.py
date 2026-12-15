"""Refresh repository metadata daily within the existing updater; isolate upstream failures."""

import argparse
import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urljoin, urlparse

import httpx
from generate_database import ROOT, encoded, normalize_source, read_json
from git_hosts import (
    PROVIDER_COOLDOWNS_PATH,
    auth_headers,
    cooldown_key,
    endpoint,
    hosts,
    release_origin,
    retry_deadline,
)
from history_files import atomic_write

try:
    from scripts.app_catalog import safe_icon
except ModuleNotFoundError:
    from app_catalog import safe_icon

try:
    from scripts.revanced_api import OFFICIAL_SOURCE as REVANCED_OFFICIAL_SOURCE
except ModuleNotFoundError:
    try:
        from revanced_api import OFFICIAL_SOURCE as REVANCED_OFFICIAL_SOURCE
    except ModuleNotFoundError:
        REVANCED_OFFICIAL_SOURCE = "https://github.com/ReVanced/revanced-patches"

REVANCED_METADATA_REPO = "https://gitlab.com/ReVanced/revanced-patches"


def metadata_for(url, payload):
    namespace, repo = urlparse(url).path.strip("/").rsplit("/", 1)
    kind = hosts().get(urlparse(url).netloc, "github")
    if kind in {"github", "gitea"}:
        owner = payload.get("owner") or {}
        return {
            "owner_name": owner.get("login") or namespace,
            "repo_name": payload.get("name") or repo,
            "owner_avatar_url": safe_icon(owner.get("avatar_url")),
            "repo_description": payload.get("description"),
            "repo_stars": payload.get("stargazers_count", payload.get("stars_count")),
            "repo_pushed_at": payload.get("pushed_at"),
            "is_repo_archived": payload.get("archived"),
        }
    group = payload.get("namespace") or {}
    avatar = group.get("avatar_url")
    return {
        "owner_name": group.get("full_path") or namespace,
        "repo_name": payload.get("path") or repo,
        "owner_avatar_url": safe_icon(avatar, base=url),
        "repo_description": payload.get("description"),
        "repo_stars": payload.get("star_count"),
        "repo_pushed_at": payload.get("last_activity_at"),
        "is_repo_archived": payload.get("archived"),
    }


def morphe_sources(root):
    manifest = read_json(root / "database/manifest.json", {})
    snapshot = manifest.get("snapshot", "")
    if not snapshot.startswith("snapshots/") or "." in snapshot:
        return set()
    folder = root / "database" / snapshot
    bundles = read_json(folder / "bundles.json", [])
    sources = read_json(folder / "sources.json", [])
    identities = {
        row["source_id"] for row in bundles if str(row.get("bundle_type", "")).startswith("Morphe:")
    }
    return {row["url"].lower() for row in sources if row["id"] in identities}


def icon_url(url, metadata, branch):
    parsed = urlparse(url)
    namespace = metadata["owner_name"]
    repo = metadata["repo_name"]
    path = "/".join(quote(part, safe="") for part in (namespace + "/" + repo).split("/"))
    ref = quote(branch, safe="")
    kind = hosts()[parsed.netloc]
    if parsed.netloc == "github.com":
        return f"https://raw.githubusercontent.com/{path}/refs/heads/{ref}/patches-bundle.png"
    origin = parsed.scheme + "://" + parsed.netloc
    if kind == "gitlab":
        return f"{origin}/{path}/-/raw/{ref}/patches-bundle.png"
    if kind == "gitea":
        return f"{origin}/{path}/raw/branch/{ref}/patches-bundle.png"
    return None


def refresh_icon(request, url, updated, now):
    metadata = updated.get("source_metadatum", {})
    branch = updated.get("default_branch")
    if not branch or not metadata:
        return
    target = icon_url(url, metadata, branch)
    if not target:
        return
    headers = {"User-Agent": "Patch-Bundle-Registry"}
    if updated.get("icon_url") == target and updated.get("icon_etag"):
        headers["If-None-Match"] = updated["icon_etag"]
    try:
        # Public raw HEADs do not consume GitHub's REST quota or download images.
        # Never send repository API credentials to a raw/content host.
        response, limited = request(target, headers, icon=True)
        if response is None or limited:
            return
        updated["icon_checked_at"] = now.isoformat()
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if response.status_code == 200 and content_type == "image/png":
            metadata["bundle_icon_url"] = target
            updated.update(icon_url=target, icon_etag=response.headers.get("etag"))
        elif response.status_code in {200, 404, 410}:
            metadata["bundle_icon_url"] = None
            updated.update(icon_url=target, icon_etag=None)
        # A 304 or transient outage keeps the last known icon.
    except (httpx.HTTPError, ValueError):
        updated["icon_checked_at"] = now.isoformat()


def response_deadline(response, now):
    if not (response.is_error or (response.is_redirect and "location" in response.headers)):
        return None
    retry = retry_deadline(response.headers.get("retry-after", ""), now)
    exhausted = response.headers.get("x-ratelimit-remaining") == "0"
    if response.status_code == 429 or (
        response.status_code == 403
        and (exhausted or "secondary rate limit" in response.text.lower())
    ):
        reset = response.headers.get("x-ratelimit-reset", "").lstrip("0")
        if exhausted and len(reset) <= 19 and reset.isascii() and reset.isdecimal():
            if now.timestamp() < int(reset) < 2**63:
                retry = max(retry or 0, int(reset))
        return retry or int(now.timestamp()) + 60
    return retry


def refresh(root, client, limit=None, now=None, workers=None):
    # Relative delays begin at response receipt, not at the start of a long refresh.
    fixed_now = now
    now = now or datetime.now(UTC)
    workers = int(os.environ.get("CATALOG_METADATA_WORKERS") or "4") if workers is None else workers
    if not 1 <= workers <= 8:
        raise ValueError("CATALOG_METADATA_WORKERS must be between 1 and 8")
    path = root / "database/repository-metadata.json"
    previous = read_json(path, {})
    inventory = read_json(root / "config/sources.json", {})
    urls = {
        normalize_source(item["patches"])
        for item in inventory.values()
        if isinstance(item, dict) and isinstance(item.get("patches"), str)
    }
    try:
        from scripts.refresh_issues import record_issue
        from scripts.source_policy import (
            PERMANENT_STATUS,
            disabled_sources,
            save_availability,
            source_availability,
        )
    except ModuleNotFoundError:
        from refresh_issues import record_issue
        from source_policy import (
            PERMANENT_STATUS,
            disabled_sources,
            save_availability,
            source_availability,
        )
    disabled = disabled_sources(inventory, root)
    availability = source_availability(root)
    checks = read_json(root / "internal/cache/release-checks.json", {})
    recovered = {url for url, completed in checks.items() if completed is True}
    result = {url.lower(): previous.get(url.lower(), {}) for url in sorted(urls)}
    morphe = morphe_sources(root)
    cooldowns = read_json(root / PROVIDER_COOLDOWNS_PATH, {})
    if not isinstance(cooldowns, dict):
        cooldowns = {}
    discovered = cooldowns.copy()
    stopped = set()
    lock = Lock()

    def blocked(origin):
        with lock:
            deadline = cooldowns.get(cooldown_key(origin))
            return origin in stopped or (
                type(deadline) is int and now.timestamp() < deadline < 2**63
            )

    def request(api, headers, *, icon=False):
        original = urlparse(api)
        send = client.head if icon else client.get
        for _ in range(11):
            origin = release_origin(api)
            if blocked(origin):
                return None, None
            response = send(api, headers=headers, follow_redirects=False)
            deadline = response_deadline(response, fixed_now or datetime.now(UTC))
            if deadline or (not icon and response.status_code == 401):
                with lock:
                    if deadline:
                        key = cooldown_key(origin)
                        prior = cooldowns.get(key)
                        if type(prior) is not int or not deadline <= prior < 2**63:
                            cooldowns[key] = deadline
                    else:
                        stopped.add(origin)
                return response, deadline
            if not response.is_redirect or "location" not in response.headers:
                return response, None
            api = urljoin(api, response.headers["location"])
            target = urlparse(api)
            # Public icons may redirect to CDNs, but API credentials must stay on their origin.
            if not icon and (target.netloc != original.netloc or target.scheme != original.scheme):
                raise ValueError("Repository metadata redirect changed origin")
        raise ValueError("Too many repository metadata redirects")

    candidates = {}
    origins = {}
    # Cache identities are case-insensitive; dispatch each identity only once.
    unique_urls = {url.lower(): url for url in sorted(urls, reverse=True)}
    # The GitLab mirror supplies metadata only. Its cooldown or request limit
    # must not keep an independently recovered official feed disabled.
    official = REVANCED_OFFICIAL_SOURCE.lower()
    if official in unique_urls and official not in disabled and official in recovered:
        availability.pop(official, None)
    for url in sorted(unique_urls.values()):
        if limit is not None and len(candidates) >= limit:
            break
        cached = result[url.lower()]
        if url.lower() in disabled:
            continue
        try:
            checked = datetime.fromisoformat(cached.get("checked_at", ""))
            icon_checked = (
                datetime.fromisoformat(cached.get("icon_checked_at", ""))
                if url.lower() in morphe else now
            )
            if (url.lower() not in availability and now - checked < timedelta(days=1)
                    and now - icon_checked < timedelta(days=1)):
                continue
        except (ValueError, TypeError):
            pass
        target_url = (
            REVANCED_METADATA_REPO
            if url.lower() == official
            else url
        )
        api = endpoint(target_url, releases=False)
        origin = release_origin(api)
        if blocked(origin):
            continue
        candidates[url] = target_url, api
        origins[url] = origin

    def fetch(url):
        target_url, api = candidates[url]
        cached = result[url.lower()]
        updated = {**cached, "checked_at": now.isoformat(),
                   "source_metadatum": dict(cached.get("source_metadatum", {}))}
        headers = auth_headers(target_url)
        if cached.get("etag") and (url.lower() not in morphe or cached.get("default_branch")):
            headers["If-None-Match"] = cached["etag"]
        cooldown = False
        try:
            response, cooldown = request(api, headers)
            if response is None:
                return None
            status = response.status_code
            updated["http_status"] = status
            if status == 200:
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError("Expected repository metadata")
                updated["source_metadatum"].update(metadata_for(target_url, payload))
                updated["default_branch"] = payload.get("default_branch")
                updated["etag"] = response.headers.get("etag")
            elif status != 304:
                print(f"Repository metadata unavailable: {url} (HTTP {status})")
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            status = None
            updated["http_status"] = None
            print(f"Repository metadata unavailable: {url}")
        if url.lower() in morphe and status in {200, 304} and not blocked(origins[url]):
            refresh_icon(request, url, updated, now)
        return url, target_url, updated, cooldown

    attempted = 0

    def consume(item):
        nonlocal attempted
        if item is None:
            return
        attempted += 1
        url, target_url, updated, cooldown = item
        status = updated.get("http_status")
        if not cooldown and status in PERMANENT_STATUS and target_url.lower() == url.lower():
            availability[url.lower()] = PERMANENT_STATUS[status]
        elif url.lower() in recovered and status in {200, 304}:
            availability.pop(url.lower(), None)
        if status not in {200, 304}:
            record_issue(root, url, "Repository metadata",
                         f"HTTP {status}" if status else "Repository request failed")
        result[url.lower()] = updated

    pending_urls = iter(candidates)
    probed_origins = set()
    remaining_urls = []
    # Probe once per origin before filling the pool so bad credentials never fan out.
    for candidate in pending_urls:
        origin = origins[candidate]
        if origin not in probed_origins:
            probed_origins.add(origin)
            consume(fetch(candidate))
        else:
            remaining_urls.append(candidate)
    pending_iter = iter(remaining_urls)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()
        while True:
            while len(pending) < workers:
                url = next(pending_iter, None)
                if url is None:
                    break
                if blocked(origins[url]):
                    continue
                pending.add(pool.submit(fetch, url))
            if not pending:
                break
            finished, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in finished:
                consume(future.result())
        # Already-started requests retain their valid results; dispatch stops immediately.
        for future in pending:
            consume(future.result())
    if cooldowns != discovered:
        atomic_write(root / PROVIDER_COOLDOWNS_PATH, encoded(cooldowns))
    save_availability(root, availability)
    if result != previous:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(encoded(result))
        temporary.replace(path)
    print(f"Repository metadata: {attempted} refresh attempts, {len(result)} registered sources")
    return result

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    with httpx.Client(timeout=20, follow_redirects=False) as client:
        refresh(Path(ROOT), client, args.limit)
