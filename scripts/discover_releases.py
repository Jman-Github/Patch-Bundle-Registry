import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse

from httpx import URL, AsyncClient, HTTPError, HTTPStatusError, InvalidURL, Response, Timeout

try:
    from scripts.git_hosts import (
        PROVIDER_COOLDOWNS_PATH,
        auth_headers,
        cooldown_key,
        endpoint,
        hosts,
        normalize_source,
        release_inventory_url,
        release_origin,
        track_release_repository,
    )
    from scripts.release_assets import (
        artifact_signature,
        asset_extension,
        choose_patch_bundle,
        release_assets,
        release_date,
        release_page_url,
    )
    from scripts.release_cache import checkpoint_paths, encode_page_entries, valid_page_entries
    from scripts.release_history import release_is_prerelease
    from scripts.reseam_api import (
        GIT_RELEASES_URL as RESEAM_GIT_RELEASES_URL,
    )
    from scripts.reseam_api import (
        HISTORY_URL as RESEAM_HISTORY_URL,
    )
    from scripts.reseam_api import (
        release_inventory as reseam_release_inventory,
    )
    from scripts.revanced_api import (
        HISTORY_URL as REVANCED_HISTORY_URL,
    )
    from scripts.revanced_api import (
        release_inventory as revanced_release_inventory,
    )
except ModuleNotFoundError:
    from git_hosts import (
        PROVIDER_COOLDOWNS_PATH,
        auth_headers,
        cooldown_key,
        endpoint,
        hosts,
        normalize_source,
        release_inventory_url,
        release_origin,
        track_release_repository,
    )
    from release_assets import (
        artifact_signature,
        asset_extension,
        choose_patch_bundle,
        release_assets,
        release_date,
        release_page_url,
    )
    from release_cache import checkpoint_paths, encode_page_entries, valid_page_entries
    from release_history import release_is_prerelease
    from reseam_api import (
        GIT_RELEASES_URL as RESEAM_GIT_RELEASES_URL,
    )
    from reseam_api import (
        HISTORY_URL as RESEAM_HISTORY_URL,
    )
    from reseam_api import (
        release_inventory as reseam_release_inventory,
    )
    from revanced_api import (
        HISTORY_URL as REVANCED_HISTORY_URL,
    )
    from revanced_api import (
        release_inventory as revanced_release_inventory,
    )

GIT_RELEASES_URL = RESEAM_GIT_RELEASES_URL
HISTORY_URL = RESEAM_HISTORY_URL
release_inventory = reseam_release_inventory

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = PROJECT_ROOT / "internal/cache"
PATCH_BUNDLES_DIR = CACHE_DIR / "bundles"
BUNDLE_SOURCES_PATH = PROJECT_ROOT / "config/sources.json"
RELEASE_CACHE_FILE = CACHE_DIR / "release_cache.json"
METADATA_PATH = CACHE_DIR / "bundle-run-metadata.json"


def _load_release_cache() -> dict[str, Any]:
    result = {}
    for path in checkpoint_paths(RELEASE_CACHE_FILE):
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
        result.update(valid_page_entries(data))
    return result


METADATA_LOCK = asyncio.Lock()
RELEASE_CACHE_LOCK = asyncio.Lock()
RELEASE_CACHE = _load_release_cache()
RELEASE_REQUESTS: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}
RELEASE_COOLDOWNS: dict[tuple[str, str, int], int] = {}


def _dump_json_sync(path: Path | str, payload: dict[str, Any]) -> None:
    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    temp = path_obj.with_name(path_obj.name + ".tmp")
    temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temp.replace(path_obj)


RepoConfig = Mapping[str, Any]

BUNDLE_METADATA: dict[str, Any] = {}
DISCOVERY_STATUS: dict[str, str] = {}
DISCOVERY_ISSUES: list[dict[str, str]] = []


def issue(source, phase, error):
    if isinstance(error, HTTPStatusError):
        reason = f"HTTP {error.response.status_code}"
    elif isinstance(error, HTTPError):
        reason = type(error).__name__
    else:
        reason = "Invalid upstream release data"
    DISCOVERY_ISSUES.append({"source": source, "phase": phase, "error": reason})


GH_PAT = os.getenv("GH_PAT")
GITLAB_TOKEN = os.getenv("GITLAB_TOKEN")

GITHUB_HEADERS: dict[str, str] = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "patch-bundle-registry/1.0 (+https://github.com/Jman-Github/Patch-Bundle-Registry)",
}
if GH_PAT:
    GITHUB_HEADERS["Authorization"] = f"Bearer {GH_PAT}"

GITLAB_HEADERS: dict[str, str] = {
    "Accept": "application/json",
    "User-Agent": "patch-bundle-registry/1.0 (+https://github.com/Jman-Github/Patch-Bundle-Registry)",
}
if GITLAB_TOKEN:
    GITLAB_HEADERS["PRIVATE-TOKEN"] = GITLAB_TOKEN

MAX_RETRIES = 5
MAX_RETRY_WAIT_SECONDS = 3600
RELEASE_PAGE_SIZE = 100
RELEASE_TOTAL_HEADERS = ("X-Total", "X-Total-Count")
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
SKIPPABLE_SOURCE_STATUS_CODES = {404, 410, 451}
HTTP_TIMEOUT = Timeout(connect=10.0, read=30.0, write=10.0, pool=30.0)
MAX_CONCURRENCY = int(os.getenv("GITHUB_API_CONCURRENCY", "6"))
HTTP_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENCY)


async def _sleep_with_backoff(attempt: int, reset_at: int | None = None) -> None:
    if reset_at:
        delay = min(MAX_RETRY_WAIT_SECONDS, max(0, reset_at - int(time.time())) + 1)
    else:
        delay = min(2**attempt, 30) + secrets.randbelow(1000) / 1000
    await asyncio.sleep(delay)


def _retry_integer(value: str) -> int:
    # Anything larger than a 64-bit timestamp already exceeds our retry window.
    # Strip padding before bounding the conversion, including on successful responses.
    digits = value.lstrip("0") or "0"
    return int(digits) if len(digits) <= 19 else 10**19


def _retry_after_at(value: str) -> int | None:
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return int(time.time()) + _retry_integer(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return int(date.timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


def _is_release_redirect(response: Response) -> bool:
    return response.is_redirect and "location" in response.headers


def _retry_policy(response: Response, attempt: int) -> tuple[bool, int | None]:
    retry_after = _retry_after_at(response.headers.get("Retry-After", ""))
    quota_exhausted = response.headers.get("X-RateLimit-Remaining") == "0"
    rate_limited = response.status_code in {403, 429} and (
        quota_exhausted
        or retry_after is not None
        or response.status_code == 429
        # Attachment errors are streamed. Never buffer an error body to classify it.
        or (response.is_stream_consumed and "secondary rate limit" in response.text.lower())
    )
    retryable = response.status_code in RETRYABLE_STATUS_CODES or rate_limited
    if not retryable:
        # A redirect or permanent error can defer the next request without retrying this URL.
        if (
            (response.is_error or _is_release_redirect(response))
            and retry_after is not None
            and time.time() < retry_after < 2**63
        ):
            return False, retry_after
        return False, None
    # Reset describes the primary quota, even during a secondary limit.
    reset_header = (
        response.headers.get("X-RateLimit-Reset") if rate_limited and quota_exhausted else None
    )
    reset_at = (
        _retry_integer(reset_header)
        if reset_header and reset_header.isascii() and reset_header.isdecimal()
        else None
    )
    # An unrepresentable deadline must not mask a valid delay in the other header.
    deadlines = [value for value in (reset_at, retry_after) if value is not None]
    if deadlines:
        reset_at = max((value for value in deadlines if value < 2**63), default=None)
        if reset_at is None:
            return False, None
    elif rate_limited:
        reset_at = int(time.time()) + 60 * (2**attempt)
    if reset_at is not None and reset_at - int(time.time()) > MAX_RETRY_WAIT_SECONDS:
        # A valid cooldown can outlast our retry budget. Keep other repositories
        # on this origin from sending requests while it is still in effect.
        return False, reset_at
    return True, reset_at


def _record_retry_policy(
    origin: tuple[str, str, int], response: Response, attempt: int,
) -> tuple[bool, int | None]:
    retryable, reset_at = _retry_policy(response, attempt)
    if reset_at is not None:
        RELEASE_COOLDOWNS[origin] = max(RELEASE_COOLDOWNS.get(origin, 0), reset_at)
    return retryable, reset_at


def _defer_attachment(origin: tuple[str, str, int], response: Response | None = None) -> bool:
    """Optional downloads can extend a provider cooldown but never wait for it."""
    if response is not None and (response.is_error or _is_release_redirect(response)):
        _record_retry_policy(origin, response, 0)
    return RELEASE_COOLDOWNS.get(origin, 0) > time.time()


async def _get_with_retries(
    client: AsyncClient, url: str, headers: dict[str, str], *, validator_url: str | None = None,
) -> Response:
    last_error: Exception | None = None
    authority = release_origin(url)
    for attempt in range(MAX_RETRIES):
        try:
            request_url = url
            redirects = 0
            while True:
                resume_at = RELEASE_COOLDOWNS.get(authority, 0)
                if resume_at - time.time() > MAX_RETRY_WAIT_SECONDS:
                    raise ValueError("Release provider cooldown exceeds the retry budget")
                if resume_at > time.time():
                    wait_seconds = min(MAX_RETRY_WAIT_SECONDS, resume_at - time.time() + 1)
                    await asyncio.sleep(wait_seconds)
                async with HTTP_SEMAPHORE:
                    # Recheck after queueing, but never hold a slot while cooling down.
                    if RELEASE_COOLDOWNS.get(authority, 0) > time.time():
                        continue
                    hop_headers = headers
                    if "If-None-Match" in headers and (
                        str(URL(request_url).copy_with(fragment=None)) != (validator_url or url)
                    ):
                        hop_headers = {k: v for k, v in headers.items() if k != "If-None-Match"}
                    response = await client.get(
                        request_url, headers=hop_headers, follow_redirects=False
                    )
                    following = None
                    if _is_release_redirect(response):
                        following = urljoin(request_url, response.headers["location"])
                        # PRIVATE-TOKEN is not stripped by clients on cross-host redirects.
                        if release_origin(following) != authority:
                            raise ValueError("Release redirect changed authority")
                        if redirects == 10:
                            raise ValueError("Too many release redirects")
                    # Publish before releasing the slot so queued repositories also pause.
                    retryable, reset_at = _record_retry_policy(authority, response, attempt)
                    if following is None:
                        break
                    request_url = following
                    redirects += 1
        except InvalidURL as exc:
            raise ValueError(f"Invalid release URL: {exc}") from exc
        except HTTPError as exc:
            last_error = exc
            if attempt + 1 < MAX_RETRIES:
                await _sleep_with_backoff(attempt)
            continue

        if response.status_code == 304:
            return response
        if retryable:
            try:
                response.raise_for_status()
            except HTTPStatusError as exc:
                last_error = exc
            if attempt + 1 < MAX_RETRIES:
                await _sleep_with_backoff(attempt, reset_at)
            continue

        # Permanent errors cannot improve on retry.
        response.raise_for_status()
        return response

    if last_error:
        raise last_error
    raise RuntimeError(f"Unable to fetch URL after {MAX_RETRIES} attempts: {url}")


def _repository_from_release_url(url: str) -> str:
    parsed = urlparse(url)
    return parsed._replace(
        path=parsed.path.removesuffix("/releases"), query="", fragment=""
    ).geturl()


def _headers_for_url(url: str) -> dict[str, str]:
    repository = _repository_from_release_url(url)
    headers = auth_headers(repository)
    headers["User-Agent"] = GITHUB_HEADERS["User-Agent"]
    if url.startswith("https://api.github.com/"):
        headers["Accept"] = GITHUB_HEADERS["Accept"]
    return headers


def _release_time(release: Mapping[str, Any]) -> str:
    # These are public text columns: preserve the provider's spelling and precision.
    return str(release_date(release) or "")


def _release_sort_time(release: Mapping[str, Any]) -> tuple[bool, datetime | None]:
    value = release_date(release)
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return False, None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    # Aware datetimes compare by instant, even when the UTC year would be out of range.
    return True, stamp


def _release_is_prerelease(release: Mapping[str, Any]) -> bool:
    return release_is_prerelease(release)


def _channel_candidate(release):
    return bool(release.get("tag_name")) and not (
        release.get("draft") or release.get("upcoming_release")
    )


def _published_release_by_tag(releases, tag):
    return next(
        (release for release in releases if release.get("tag_name") == tag
         and _channel_candidate(release)),
        None,
    )


def _validate_release_page(page):
    if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
        raise ValueError("Release response is not a list of objects")
    for release in page:
        if release.get("draft") is True or release.get("upcoming_release") is True:
            continue
        # The archive must round-trip through strict JSON and UTF-8 consumers.
        json.dumps(release, ensure_ascii=False, allow_nan=False).encode("utf-8")
        for flag in ("draft", "upcoming_release", "prerelease"):
            if flag in release and not isinstance(release[flag], bool):
                raise ValueError(f"Release {flag} must be a boolean")
        for field in (
            "name", "target_commitish", "body", "description", "created_at", "published_at",
            "released_at", "updated_at",
        ):
            if release.get(field) is not None and not isinstance(release[field], str):
                raise ValueError(f"Release {field} must be a string or null")
        tag = release.get("tag_name")
        upstream_id = release.get("id")
        if upstream_id is None and not tag:
            raise ValueError("Release has neither an upstream ID nor a tag")
        if upstream_id is not None and not (
            type(upstream_id) is int or (isinstance(upstream_id, str) and upstream_id.strip())
        ):
            raise ValueError("Release ID must be an integer or a nonblank string")
        if tag is not None and not isinstance(tag, str):
            raise ValueError("Release tag must be a string")
        if tag and not tag.strip():
            raise ValueError("Release tag contains only whitespace")
        if not release.get("html_url") and not isinstance(release.get("_links", {}), Mapping):
            raise ValueError("Release links must be an object")
        # Validate every published release, including non-selected channels,
        # before caching or making its inventory authoritative for reconciliation.
        release_assets(release, strict_urls=True)


def _same_release_page(left, right):
    return left.copy_with(query=None) == right.copy_with(query=None) and left.params == right.params


def _numbered_release_page(url):
    pages = url.params.get_list("page")
    if len(pages) > 1:
        raise ValueError("Ambiguous release page number")
    if pages and pages[0].isascii() and pages[0].isdecimal():
        number = int(pages[0])
        if number < 1:
            raise ValueError("Invalid release page number")
        return number
    return None


def _release_page_range(response, count, position):
    page = response.headers.get("X-Page")
    if page is not None and (not page.isascii() or not page.isdecimal() or int(page) != position):
        raise ValueError("Unexpected release page number; inventory incomplete")
    total = response.headers.get("X-Total-Pages")
    final_page = None
    if total is not None:
        if not total.isascii() or not total.isdecimal() or (int(total) == 0 and count):
            raise ValueError("Invalid total release page count")
        # An empty inventory can report zero pages while the requested page is one.
        final_page = max(1, int(total))
    if last := response.links.get("last", {}).get("url"):
        try:
            last_url = response.url.join(last)
        except InvalidURL as exc:
            raise ValueError("Invalid last release page URL") from exc
        linked_page = _numbered_release_page(last_url)
        if linked_page is None and _same_release_page(last_url, response.url):
            linked_page = position  # A self-link also declares this the final page.
        if final_page is not None and linked_page is not None and linked_page != final_page:
            raise ValueError("Conflicting last release page and total page count")
        return last_url, final_page if final_page is not None else linked_page
    return None, final_page


def _release_total(response, previous):
    # GitLab and Gitea can report a collection size even when the last page omits it.
    total = previous
    for header in RELEASE_TOTAL_HEADERS:
        value = response.headers.get(header)
        if value is None:
            continue
        if not value.isascii() or not value.isdecimal():
            raise ValueError("Invalid release total")
        reported = int(value)
        if total is not None and total != reported:
            raise ValueError("Provider release total changed during discovery")
        total = reported
    return total


def _gitlab_release_defaults(url):
    path = urlparse(str(url)).path
    match = re.fullmatch(r"/api/v4/projects/([^/]+)/releases", path)
    if not match:
        return {}
    project = unquote(match[1])
    echoed = url.params.get_list("id")
    if echoed and echoed != [project]:
        raise ValueError("Release pagination changed repository")
    return {"id": [project], "order_by": ["released_at"], "sort": ["desc"]}


def _next_release_page(
    response, count, cached=None, *, last_url, infer_numbered, cursor, size, confirmed_size,
    reached_total,
):
    links = response.links
    if link := links.get("next", {}).get("url"):
        following = urljoin(str(response.url), link)
        try:
            target = URL(following)
        except InvalidURL as exc:
            raise ValueError("Invalid next release page URL") from exc
        _gitlab_release_defaults(target)
        if infer_numbered and confirmed_size is not None:
            if _numbered_release_page(target) is not None and not (
                "per_page" in target.params or "limit" in target.params
            ):
                # A provider's default width can put page 2 at a different offset.
                for key in ("per_page", "limit"):
                    if key in response.url.params:
                        return str(target.copy_set_param(key, confirmed_size))
        return following
    page_number = response.headers.get("X-Next-Page")
    if page_number:
        if not page_number.isascii() or not page_number.isdecimal() or int(page_number) < 1:
            raise ValueError("Invalid next release page number")
        return str(response.url.copy_set_param("page", page_number))
    if last_url is not None:
        same_endpoint = last_url.copy_with(query=None) == response.url.copy_with(query=None)
        if same_endpoint and last_url.params == response.url.params:
            return None
        # GitLab echoes the encoded project and implicit sort on its last link.
        # Only accept defaults for this exact project, never changed filters.
        defaults = _gitlab_release_defaults(response.url)
        keys = (
            last_url.params.keys() | response.url.params.keys()
            if defaults else last_url.params.keys()
        )
        if (
            not same_endpoint
            or "page" not in last_url.params
            or any(
                last_url.params.get_list(key) != (
                    response.url.params.get_list(key) or defaults.get(key, [])
                )
                for key in keys - {"page"}
            )
        ):
            raise ValueError("Last release page has no usable continuation")
        current = int(response.url.params.get("page", "1"))
        final = int(last_url.params["page"])
        if not 1 <= current <= final:
            raise ValueError("Invalid release page range")
        return str(response.url.copy_set_param("page", current + 1)) if current < final else None
    if page_number == "" or "prev" in links or reached_total:
        return None
    if not infer_numbered:
        if cursor and cached is not None:
            raise ValueError("Cached cursor page needs provider confirmation")
        return None
    params = response.url.params
    page_size = size if size is not None else RELEASE_PAGE_SIZE
    if cached is not None:
        following = cached.get("next_url")
        if count >= page_size and following is None:
            raise ValueError("Full cached release page is missing its continuation")
        if isinstance(following, str):
            target = urlparse(following)
            current = urlparse(str(response.url))
            query = parse_qs(target.query, keep_blank_values=True)
            filters = parse_qs(current.query, keep_blank_values=True)
            page = filters.pop("page", ["1"])
            # A headerless 304 validates the body. Only the next consecutive numbered
            # URL is reconstructible locally. Confirm opaque cursors with the provider.
            if (
                target.path != current.path or len(page) != 1 or not page[0].isdecimal()
                or query != {**filters, "page": [str(int(page[0]) + 1)]}
            ):
                raise ValueError("Cached continuation needs provider confirmation")
        return following
    if count < page_size:
        return None
    page_number = str(int(params.get("page", "1")) + 1)
    return str(response.url.copy_set_param("page", page_number))


def _check_pagination(page, following, origin, position, visited, seen_releases, repositories):
    if following is not None:
        if not isinstance(following, str) or not following:
            raise ValueError("Invalid next release page URL")
        if release_origin(following) != origin:
            raise ValueError("Release pagination changed authority")
        repositories = track_release_repository(repositories, following)
        if following in visited:
            raise ValueError("Cyclic release pagination")
        try:
            next_page = _numbered_release_page(URL(following))
        except InvalidURL as exc:
            raise ValueError("Invalid next release page URL") from exc
        if next_page is not None and next_page != position + 1:
            raise ValueError("Nonconsecutive release pages; inventory incomplete")
    keys = [("id", str(row["id"])) for row in page if row.get("id") is not None]
    keys.extend(("tag", row["tag_name"]) for row in page if _channel_candidate(row))
    identities = set(keys)
    if len(identities) != len(keys):
        raise ValueError("Upstream repeated releases within a page; inventory incomplete")
    if page and not identities:
        # Draft-only pages may have no identifiers. Still detect a repeating page.
        payload = json.dumps(page, sort_keys=True, separators=(",", ":")).encode()
        identities.add(("page", hashlib.sha256(payload).hexdigest()))
    if not seen_releases.isdisjoint(identities):
        raise ValueError("Upstream repeated releases across pages; inventory incomplete")
    seen_releases.update(identities)
    return repositories


def _inventory_endpoint(repo_url):
    return release_inventory_url(endpoint(repo_url))


class UnavailableReleaseEndpoint(HTTPStatusError):
    """The provider reported that the repository's initial release endpoint is unavailable."""


def _write_release_checkpoint(path, pages):
    _dump_json_sync(path, encode_page_entries(pages))


async def _fetch_releases(client: AsyncClient, api_url: str) -> list[dict[str, Any]]:
    reseam_api = api_url == RESEAM_HISTORY_URL
    revanced_api = api_url == REVANCED_HISTORY_URL
    custom_api = reseam_api or revanced_api
    # Pagination can use numeric project IDs. Authenticate against the original repository.
    base_headers = (
        {"Accept": "application/json", "User-Agent": GITHUB_HEADERS["User-Agent"]}
        if custom_api else _headers_for_url(api_url)
    )
    origin = release_origin(api_url)
    releases = []
    next_url = api_url
    first_page = _numbered_release_page(URL(api_url)) or 1
    visited = set()
    served_urls = set()
    seen_releases = set()

    async def fetch_page(url, headers, validator_url=None):
        try:
            return await _get_with_retries(client, url, headers, validator_url=validator_url)
        except HTTPStatusError as exc:
            if (
                len(visited) == 1 and exc.response.status_code in SKIPPABLE_SOURCE_STATUS_CODES
                and RELEASE_COOLDOWNS.get(origin, 0) <= time.time()
            ):
                raise UnavailableReleaseEndpoint(
                    str(exc), request=exc.request, response=exc.response
                ) from exc
            raise

    # Keep a provider's last-page hint across responses that omit pagination headers.
    last_page_number = None
    release_total = None
    last_cursor_url = None
    numbered_page_size = None
    reported_sizes = {}
    inventory_repositories = track_release_repository({}, api_url)

    def validate_page(page, response, cached=None):
        nonlocal last_page_number, last_cursor_url, inventory_repositories
        nonlocal numbered_page_size, release_total
        served_url = response.url.copy_with(fragment=None)
        if served_url in served_urls:
            raise ValueError("Release pagination revisited a previous page after redirects")
        _validate_release_page(page)
        if revanced_api and cached is not None and len(page) == 1 and (
            cached.get("history_list_confirmed") is not True
        ):
            # Older checkpoints normalized a latest-release object and a one-row list identically.
            raise ValueError("Cached ReVanced history needs confirmation from a release list")
        ordinal = len(visited)
        position = first_page + ordinal - 1
        # The first response can redirect a renamed repository to its canonical route.
        repositories = track_release_repository(
            inventory_repositories, str(response.url), canonical=ordinal == 1,
        )
        last_url, page_count = _release_page_range(response, len(page), position)
        if (cached and cached.get("reported_page_range") and last_url is None
                and page_count is None and last_page_number is None and last_cursor_url is None):
            # The ETag covers this page's body. Recover the collection boundary from the host.
            raise ValueError("Cached page needs a current provider page range")
        if (
            last_cursor_url is not None and last_url is not None
            and not _same_release_page(last_cursor_url, last_url)
        ):
            raise ValueError("Last release cursor changed during discovery")
        if page_count is None:
            page_count = last_page_number
        elif last_page_number is not None and page_count != last_page_number:
            raise ValueError("Release page count changed during discovery; inventory incomplete")

        page_number = _numbered_release_page(response.url)
        if page_number is not None and page_number != position:
            raise ValueError("Unexpected release page number; inventory incomplete")
        if last_url is None:
            if last_cursor_url is not None:
                last_url = last_cursor_url
            elif page_count is not None and (ordinal == 1 or page_number is not None):
                last_url = response.url.copy_set_param("page", page_count)
        # Only the initial URL and numbered pages support a synthesized page parameter.
        cursor = not custom_api and page_number is None and (
            ordinal > 1 or bool(response.url.params.get("page"))
        )
        # Hosts can cap a requested page size and omit that header on later pages.
        params = response.url.params
        requested_size = params.get("per_page", params.get("limit"))
        reported_size = response.headers.get("X-Per-Page")
        if reported_size is None and cached is not None:
            reported_size = cached.get("reported_page_size")
        if reported_size is None:
            reported_size = reported_sizes.get(requested_size)
        size = reported_size if reported_size is not None else requested_size
        if size is not None:
            if (
                not isinstance(size, str) or not size.isascii() or not size.isdecimal()
                or int(size) < 1
            ):
                raise ValueError("Invalid release page size")
            size = int(size)
            if not cursor and numbered_page_size is not None and size != numbered_page_size:
                raise ValueError("Numbered release page size changed during discovery")
        total = _release_total(response, release_total)
        if total is None and cached and cached.get("reported_release_total"):
            # A 304 validates this page's body, but the collection size may have changed.
            raise ValueError("Cached page needs a current provider release total")
        collected = len(releases) + len(page)
        # A reported width or a full page confirms the offset used by numbered links.
        confirmed_size = (
            size if reported_size is not None or len(page) == size else numbered_page_size
        )
        following = _next_release_page(
            response, len(page), cached, last_url=last_url,
            infer_numbered=not custom_api and not cursor, cursor=cursor, size=size,
            confirmed_size=confirmed_size, reached_total=first_page == 1 and collected == total,
        )
        if following and last_url is not None and _same_release_page(last_url, response.url):
            raise ValueError("Release inventory ended outside its advertised page range")
        if page_count is not None and (
            position > page_count or (following is None) != (position == page_count)
        ):
            raise ValueError("Release inventory ended outside its advertised page range")
        if custom_api and (
            following is not None or "prev" in response.links
            or (cached is not None and cached.get("next_url") is not None)
        ):
            raise ValueError("Unexpected pagination for a single-document inventory")
        if first_page == 1 and total is not None:
            if collected > total or (following is None and collected != total):
                raise ValueError("Inventory does not match the provider release total")
        inventory_repositories = _check_pagination(
            page, following, origin, position, visited, seen_releases, repositories
        )
        release_total = total
        served_urls.add(served_url)
        if reported_size is not None:
            reported_sizes[requested_size] = reported_size
        numbered_page_size = None if cursor else confirmed_size
        last_page_number = page_count
        if last_url is not None:
            last_cursor_url = last_url if _numbered_release_page(last_url) is None else None
        return following, reported_size

    while next_url:
        visited.add(next_url)
        page_budget = int(os.environ.get("HISTORY_MAX_PAGES", "0"))
        if page_budget and len(visited) > page_budget:
            raise ValueError("Historical inventory incomplete: configured page budget reached")
        headers = base_headers.copy()
        cached = RELEASE_CACHE.get(next_url)
        # Only a single entity tag can validate this page's saved representation.
        # HTTPX encodes string headers as ASCII.
        if cached and re.fullmatch(r'(?:W/)?"[\x21\x23-\x7e]*"', cached["etag"]):
            headers["If-None-Match"] = cached["etag"]
        request_url = next_url
        if next_url == api_url and not custom_api and not urlparse(api_url).query:
            kind = hosts().get(
                urlparse(normalize_source(_repository_from_release_url(api_url))).netloc
            )
            size_param = "limit" if kind == "gitea" else "per_page"
            request_url += "?" + urlencode({size_param: RELEASE_PAGE_SIZE})
        validator_url = cached.get("response_url", request_url) if cached else None
        response = await fetch_page(request_url, headers, validator_url)
        if response.status_code == 304:
            if "If-None-Match" not in headers:
                raise ValueError(f"Received 304 without a cache validator for {next_url}")
            page = cached["releases"]
            try:
                if str(response.url.copy_with(fragment=None)) != validator_url:
                    raise ValueError("304 response came from a different release page")
                etag = response.headers.get("ETag", cached["etag"])
                # If-None-Match uses weak comparison, but the opaque tag must still match.
                if etag.removeprefix("W/") != cached["etag"].removeprefix("W/"):
                    raise ValueError("304 ETag does not match the cached release page")
                following, reported_size = validate_page(page, response, cached)
            except ValueError as cache_error:
                # A server's ETag cannot attest to the integrity of the local checkpoint.
                del headers["If-None-Match"]
                response = await fetch_page(request_url, headers)
                if response.status_code == 304:
                    raise ValueError("Unconditional release request returned 304") from cache_error
        if response.status_code != 304:
            if response.status_code != 200:
                raise ValueError(f"Incomplete release response: HTTP {response.status_code}")
            try:
                page = response.json()
            except RecursionError as exc:
                raise ValueError("Release response exceeds the JSON nesting limit") from exc
            if reseam_api:
                page = reseam_release_inventory(page)
            elif revanced_api:
                page = revanced_release_inventory(page, require_history=True)
            following, reported_size = validate_page(page, response)
        default_etag = cached["etag"] if response.status_code == 304 else ""
        entry = {
            "etag": response.headers.get("ETag", default_etag), "releases": page,
            "response_url": str(response.url.copy_with(fragment=None)),
        }
        if any(header in response.headers for header in RELEASE_TOTAL_HEADERS) or (
            response.status_code == 304 and cached.get("reported_release_total")
        ):
            entry["reported_release_total"] = True
        if ("X-Total-Pages" in response.headers or response.links.get("last", {}).get("url")
                or (response.status_code == 304 and cached.get("reported_page_range"))):
            entry["reported_page_range"] = True
        if revanced_api and len(page) == 1:
            entry["history_list_confirmed"] = True
        if following is not None:
            entry["next_url"] = following
        if reported_size is not None or following is not None:
            entry["reported_page_size"] = reported_size
        if response.status_code != 304 or entry != cached:
            # Checkpoint each successful page even if a later page fails.
            async with RELEASE_CACHE_LOCK:
                page_path = (
                    RELEASE_CACHE_FILE.parent
                    / "release-pages"
                    / (hashlib.sha256(next_url.encode()).hexdigest() + ".json")
                )
                await asyncio.to_thread(
                    _write_release_checkpoint, page_path, {next_url: entry}
                )
                RELEASE_CACHE[next_url] = entry
        releases.extend(page)
        next_url = following
    return releases


async def get_latest_release(
    client: AsyncClient,
    repo_url: str,
    prerelease: bool,
    latest_flag: bool = False,
    *,
    required_extensions: tuple[str, ...] = (".jar", ".rvp", ".mpp", ".reseam"),
) -> tuple[
    str | None,
    str | None,
    str | None,
    dict[str, str | None] | None,
    str | None,
    str | None,
]:
    api_url = _inventory_endpoint(repo_url)
    # Creation happens before yielding, so all variants share successes and failures.
    if api_url not in RELEASE_REQUESTS:
        RELEASE_REQUESTS[api_url] = asyncio.create_task(_fetch_releases(client, api_url))
    releases = await RELEASE_REQUESTS[api_url]
    if not releases:
        print(f"No releases found for {repo_url}")
        return None, None, None, None, None, None
    releases = [release for release in releases if _channel_candidate(release)]
    if latest_flag:
        filtered_releases = sorted(releases, key=_release_sort_time, reverse=True)
    elif prerelease:
        filtered_releases = sorted(
            (r for r in releases if _release_is_prerelease(r)), key=_release_sort_time, reverse=True
        )
    else:
        filtered_releases = sorted(
            (r for r in releases if not _release_is_prerelease(r)),
            key=_release_sort_time,
            reverse=True,
        )
    file_types = (".jar", ".apk", ".rvp", ".mpp", ".reseam")
    for release in filtered_releases:
        assets = release_assets(release)
        available = {}
        for asset in assets:
            if asset_extension(asset) == ".apk":
                available[".apk"] = asset
        bundle = choose_patch_bundle(assets)
        if bundle:
            available[asset_extension(bundle)] = bundle
        selected = next((available[ext] for ext in required_extensions if ext in available), None)
        if selected is None:
            continue
        download_urls = {
            ext: available[ext]["url"] if ext in available else None for ext in file_types
        }
        download_urls["provider_digest"] = selected.get("provider_digest")
        signature = artifact_signature(
            selected["url"], assets, paired_by_provider=api_url == REVANCED_HISTORY_URL
        )
        return (
            release["tag_name"], _release_time(release),
            release.get("body") or release.get("description") or "",
            download_urls, signature, release_page_url(release),
        )
    print(f"No suitable release with {required_extensions} assets found for {repo_url}")
    return None, None, None, None, None, None


async def fetch_release_data(
    client: AsyncClient, source: str, repo: Mapping[str, Any]
) -> bool | None:
    try:
        if repo.get("disabled", False) or source in DISABLED_ALIASES:
            return None
        prerelease = repo.get("prerelease", False)
        latest_flag = repo.get("latest", False)
        patches_repo = repo.get("patches")
        if not isinstance(patches_repo, str) or not patches_repo:
            print(f"Patch repository not defined for {source}; skipping.")
            return None
        (
            patches_version,
            patches_created_at,
            patches_description,
            patches_download_urls,
            patches_signature_url,
            patches_release_url,
        ) = await get_latest_release(client, patches_repo, prerelease, latest_flag)
        if not patches_download_urls:
            DISCOVERY_STATUS[source] = "no_matching_release"
            return None
        info_dict: dict[str, Any]
        cached_releases = await RELEASE_REQUESTS[_inventory_endpoint(patches_repo)]
        selected_release = _published_release_by_tag(cached_releases, patches_version) or {}
        metadata_entry: dict[str, Any] = {
            "source": source,
            "base_source": re.sub(r"-(latest|stable|dev)$", "", source),
            "artifact_path": "",
            "type": "",
            "is_prerelease": _release_is_prerelease(selected_release),
            "patches": {
                "version": patches_version or "",
                "published_at": patches_created_at or "",
                "notes": patches_description or "",
                "release_url": patches_release_url or "",
                "download_url": "",
                "signature_url": patches_signature_url or "",
            },
        }
        if patches_download_urls[".reseam"]:
            info_dict = {
                "created_at": patches_created_at,
                "description": patches_description or "",
                "download_url": patches_download_urls[".reseam"],
                "bundle_type": "Reseam",
                "signature_download_url": patches_signature_url,
                "version": patches_version,
            }
            metadata_entry["type"] = "reseam"
            metadata_entry["patches"]["download_url"] = patches_download_urls[".reseam"]
        elif patches_download_urls[".mpp"]:
            info_dict = {
                "created_at": patches_created_at,
                "description": patches_description or "",
                "download_url": patches_download_urls[".mpp"],
                "bundle_type": "Morphe:V1",
                "signature_download_url": patches_signature_url,
                "version": patches_version,
            }
            metadata_entry["type"] = "mpp"
            metadata_entry["patches"]["download_url"] = patches_download_urls[".mpp"]
        elif patches_download_urls[".rvp"]:
            info_dict = {
                "created_at": patches_created_at,
                "description": patches_description or "",
                "download_url": patches_download_urls[".rvp"],
                "bundle_type": "ReVanced:v22",
                "signature_download_url": patches_signature_url,
                "version": patches_version,
            }
            metadata_entry["type"] = "rvp"
            metadata_entry["patches"]["download_url"] = patches_download_urls[".rvp"]
        else:
            jar_url = patches_download_urls[".jar"]
            if jar_url:
                integration_repo = repo.get("integration")
                # A legacy patch JAR is a complete catalog artifact. An optional
                # integrations APK enriches it without gating discovery.
                info_dict = {
                    "created_at": patches_created_at,
                    "description": patches_description or "",
                    "signature_download_url": patches_signature_url,
                    "patches": {"version": patches_version, "url": jar_url},
                    "bundle_type": "ReVanced:v21",
                }
                metadata_entry["type"] = "split"
                metadata_entry["patches"]["download_url"] = jar_url
                integrations_download_urls = None
                if isinstance(integration_repo, str) and integration_repo:
                    try:
                        (
                            integrations_version,
                            integrations_created_at,
                            integrations_description,
                            integrations_download_urls,
                            integrations_signature_url,
                            integrations_release_url,
                        ) = await get_latest_release(
                            client,
                            integration_repo,
                            prerelease,
                            latest_flag,
                            required_extensions=(".apk",),
                        )
                    except (HTTPError, ValueError) as exc:
                        issue(patches_repo, "Integrations", exc)
                        print(f"Optional integrations unavailable for {source}: {exc}")
                if integrations_download_urls and integrations_download_urls[".apk"]:
                    apk_url = integrations_download_urls[".apk"]
                    info_dict["integrations"] = {"version": integrations_version, "url": apk_url}
                    metadata_entry["type"] = "split"
                    metadata_entry["patches"]["download_url"] = jar_url
                    metadata_entry["integrations"] = {
                        "version": integrations_version or "",
                        "published_at": integrations_created_at or "",
                        "notes": integrations_description or "",
                        "release_url": integrations_release_url or "",
                        "download_url": apk_url,
                        "signature_url": integrations_signature_url or "",
                    }
            else:
                print(f"No relevant .rvp, .mpp, .reseam, or .jar assets found for {source}")
                DISCOVERY_STATUS[source] = "no_matching_release"
                return None
        base_source = re.sub(r"-(latest|stable|dev)$", "", source)
        directory = PATCH_BUNDLES_DIR / f"{base_source}-patch-bundles"
        directory.mkdir(parents=True, exist_ok=True)
        filepath = directory / f"{source}-patches-bundle.json"
        info_dict["is_prerelease"] = metadata_entry["is_prerelease"]
        info_dict["provider_digest"] = patches_download_urls.get("provider_digest")
        if patches_release_url:
            info_dict["release_url"] = patches_release_url
        await asyncio.to_thread(_dump_json_sync, filepath, info_dict)
        relative_filepath = filepath.relative_to(PROJECT_ROOT)
        print(f"Latest release information saved to {relative_filepath}")
        DISCOVERY_STATUS[source] = "available"
        metadata_entry["artifact_path"] = str(relative_filepath)
        async with METADATA_LOCK:
            BUNDLE_METADATA[source] = metadata_entry
        return True
    except HTTPStatusError as exc:
        issue(repo.get("patches", source), "Release check", exc)
        DISCOVERY_STATUS[source] = "upstream_unavailable"
        status_code = exc.response.status_code
        if isinstance(exc, UnavailableReleaseEndpoint):
            print(
                f"Skipping {source}: release data unavailable ({status_code}) for {exc.request.url}"
            )
            return None
        print(f"Error in fetch_release_data for {source}: {exc}")
        return False
    except (HTTPError, InvalidURL, ValueError) as exc:
        issue(repo.get("patches", source), "Release check", exc)
        DISCOVERY_STATUS[source] = "upstream_unavailable"
        print(f"Error in fetch_release_data for {source}: {exc}")
        return False


def _load_sources_sync() -> dict[str, Any]:
    with BUNDLE_SOURCES_PATH.open(encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict):
        raise ValueError("config/sources.json does not contain object data")
    return data


async def _save_provider_cooldowns(
    path: Path, previous: dict[str, int] | None = None,
) -> dict[str, int]:
    now = time.time()
    pending = {
        cooldown_key(origin): deadline
        for origin, deadline in RELEASE_COOLDOWNS.items()
        if now < deadline < 2**63
    }
    if pending and pending != previous:
        await asyncio.to_thread(_dump_json_sync, path, pending)
    return pending


DISABLED_ALIASES = set()


async def main() -> int:
    started_at = datetime.now(timezone.utc).isoformat()  # noqa: UP017
    RELEASE_REQUESTS.clear()
    RELEASE_COOLDOWNS.clear()
    BUNDLE_METADATA.clear()
    DISCOVERY_STATUS.clear()
    DISCOVERY_ISSUES.clear()
    try:
        cooldowns_path = PROJECT_ROOT / PROVIDER_COOLDOWNS_PATH
        await asyncio.to_thread(cooldowns_path.unlink, missing_ok=True)
        # Recovery must use a completed check from this discovery run, never
        # restored channel statuses after a discovery process crashes.
        checks_path = PROJECT_ROOT / "internal/cache/release-checks.json"
        await asyncio.to_thread(_dump_json_sync, checks_path, {})
        raw_sources = await asyncio.to_thread(_load_sources_sync)
        try:
            from scripts.source_policy import disabled_sources, source_channels
        except ModuleNotFoundError:
            from source_policy import disabled_sources, source_channels
        sources: dict[str, RepoConfig] = source_channels(raw_sources, PROJECT_ROOT)
        try:
            from scripts.git_hosts import normalize_source
        except ModuleNotFoundError:
            from git_hosts import normalize_source
        disabled = disabled_sources(sources, PROJECT_ROOT)
        DISABLED_ALIASES.clear()
        DISABLED_ALIASES.update(
            name
            for name, settings in sources.items()
            if settings.get("patches")
            and normalize_source(settings["patches"], PROJECT_ROOT).lower() in disabled
        )
        async with AsyncClient(timeout=HTTP_TIMEOUT) as client:
            tasks = [fetch_release_data(client, source, repo) for source, repo in sources.items()]
            results = await asyncio.gather(*tasks, return_exceptions=True)
        pending = await _save_provider_cooldowns(cooldowns_path)
        try:
            from scripts.release_history import save_history
        except ModuleNotFoundError:
            from release_history import save_history
        try:
            from scripts.source_policy import (
                PERMANENT_STATUS,
                save_availability,
                source_availability,
            )
        except ModuleNotFoundError:
            from source_policy import PERMANENT_STATUS, save_availability, source_availability
        availability = source_availability(PROJECT_ROOT)
        release_sets = {}
        for settings in sources.values():
            repo = settings.get("patches")
            if not repo:
                continue
            task = RELEASE_REQUESTS.get(_inventory_endpoint(repo))
            if task and task.done() and not task.cancelled():
                error = task.exception()
                canonical = normalize_source(repo).lower()
                if error is None:
                    release_sets[canonical] = task.result()
                elif not isinstance(error, HTTPError | ValueError):
                    raise error
                elif isinstance(error, UnavailableReleaseEndpoint):
                    availability[canonical] = PERMANENT_STATUS[error.response.status_code]
        try:
            from scripts.reseam_changelog import (
                enrich_reseam_releases,
                publisher_release_notes,
                reseam_notes_for_tag,
            )
        except ModuleNotFoundError:
            from reseam_changelog import (
                enrich_reseam_releases,
                publisher_release_notes,
                reseam_notes_for_tag,
            )
        # The extra asset fetch is optional. It cannot invalidate an otherwise
        # authoritative release inventory or force binary extraction to rerun.
        prioritized_reseam = {
            (
                normalize_source(sources[alias]["patches"], PROJECT_ROOT).lower(),
                metadata["patches"]["version"],
            )
            for alias, metadata in BUNDLE_METADATA.items()
            if metadata.get("type") == "reseam"
        }
        async with AsyncClient(timeout=HTTP_TIMEOUT) as client:
            await enrich_reseam_releases(
                client, PROJECT_ROOT, release_sets, prioritized=prioritized_reseam,
                defer_attachment=_defer_attachment,
            )
        await _save_provider_cooldowns(cooldowns_path, pending)
        for alias, metadata in BUNDLE_METADATA.items():
            if metadata.get("type") != "reseam":
                continue
            repository = normalize_source(sources[alias]["patches"], PROJECT_ROOT).lower()
            selected = _published_release_by_tag(
                release_sets.get(repository, []), metadata["patches"]["version"]
            )
            if selected is None:
                continue
            notes = (
                reseam_notes_for_tag(selected).get("description")
                or publisher_release_notes(selected)
            )
            if not isinstance(notes, str) or not notes.strip():
                continue
            metadata["patches"]["notes"] = notes
            path = PROJECT_ROOT / metadata["artifact_path"]
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("description") != notes:
                raw["description"] = notes
                await asyncio.to_thread(_dump_json_sync, path, raw)
        await asyncio.to_thread(save_availability, PROJECT_ROOT, availability)
        await asyncio.to_thread(
            _dump_json_sync, checks_path, {canonical: True for canonical in release_sets}
        )
        try:
            from scripts.release_archive import reconcile_archive
        except ModuleNotFoundError:
            from release_archive import reconcile_archive

        archive = await asyncio.to_thread(reconcile_archive, PROJECT_ROOT, sources, release_sets)
        await asyncio.to_thread(save_history, PROJECT_ROOT, sources, release_sets)
        had_task_failure = False
        for (source, _), result in zip(sources.items(), results, strict=False):
            if isinstance(result, Exception):
                print(f"Task for {source} failed: {result}")
                had_task_failure = True
            # Expected provider failures have already been recorded as issues.
        incomplete_sources = [
            row
            for row in archive["sources"].values()
            if row["configured"] and row.get("required", True) and row["status"] != "complete"
        ]
        for row in incomplete_sources:
            canonical = row["source_url"].lower()
            reason = availability.get(canonical) or row.get("error") or row["status"]
            print(f"Historical reconciliation incomplete for {row['source_url']}: {reason}")
        try:
            from scripts.refresh_issues import record_issue
        except ModuleNotFoundError:
            from refresh_issues import record_issue
        for row in DISCOVERY_ISSUES:
            record_issue(PROJECT_ROOT, **row)
        timestamp = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        metadata_payload = {
            "generated_at": timestamp,
            "started_at": started_at,
            "status": "FAILED" if had_task_failure else "COMPLETED",
            "error": (
                "One or more release sources could not be refreshed" if had_task_failure else None
            ),
            "issues": len(DISCOVERY_ISSUES),
            "bundles": BUNDLE_METADATA,
        }
        await asyncio.to_thread(_dump_json_sync, METADATA_PATH, metadata_payload)
        if os.environ.get("CATALOG_BACKEND") != "d1":
            await asyncio.to_thread(_write_release_checkpoint, RELEASE_CACHE_FILE, RELEASE_CACHE)
        await asyncio.to_thread(
            _dump_json_sync, PATCH_BUNDLES_DIR / "discovery-status.json", DISCOVERY_STATUS
        )
        print(f"Checked {len(sources)} sources using {len(RELEASE_REQUESTS)} release requests.")
        return 1 if had_task_failure else 0
    except Exception as exc:
        print(f"Error in main: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
