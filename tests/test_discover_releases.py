import asyncio
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import discover_releases as bundles

REPO = "https://api.github.com/repos/example/patches"


def release(version: str, prerelease: bool = False) -> dict[str, object]:
    return {
        "tag_name": version,
        "published_at": "2026-10-07T12:00:00Z" if prerelease else "2026-10-06T12:00:00Z",
        "prerelease": prerelease,
        "assets": [{"browser_download_url": f"https://example.com/{version}/patches.rvp"}],
    }


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setattr(bundles, "RELEASE_CACHE_FILE", tmp_path / "release_cache.json")
    monkeypatch.setattr(bundles, "RELEASE_CACHE", {})
    monkeypatch.setattr(bundles, "RELEASE_REQUESTS", {})
    monkeypatch.setattr(bundles, "RELEASE_COOLDOWNS", {})
    monkeypatch.setattr(bundles, "HTTP_SEMAPHORE", asyncio.Semaphore(6))
    monkeypatch.setattr(bundles, "_sleep_with_backoff", AsyncMock())
    yield


@pytest.mark.parametrize("newest_artifact", ["patch", "integration"])
def test_patch_and_integration_selection_skip_releases_without_required_artifacts(
    newest_artifact,
) -> None:
    requests = []
    patch = release("patch-v1")
    patch["assets"] = [{"browser_download_url": "https://example.com/patches.jar"}]
    apk = release("apk-v2")
    apk["assets"] = [{"browser_download_url": "https://example.com/integrations.apk"}]
    newest = patch if newest_artifact == "patch" else apk
    newest["published_at"] = "2026-10-08T12:00:00Z"

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=[apk, patch])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            selected = await bundles.get_latest_release(client, REPO, False)
            assert selected[0] == "patch-v1"
            # Artifact selection changes without another release-list request.
            integration = await bundles.get_latest_release(
                client, REPO, False, required_extensions=(".apk",)
            )
            assert integration[0] == "apk-v2"
        assert len(requests) == 1

    asyncio.run(run())


@pytest.mark.parametrize("integration_assets,expected_signature", [
    (["integrations.apk", "integrations.apk.asc"], "integrations.apk.asc"),
    (["patches.jar", "patches.jar.asc", "integrations.apk", "integrations.apk.asc"],
     "integrations.apk.asc"),
    (["patches.jar", "patches.jar.asc", "integrations.apk"], None),
    (["patches.jar", "signature.asc", "integrations.apk"], None),
])
def test_integration_metadata_uses_the_selected_apks_signature(
    tmp_path, monkeypatch, integration_assets, expected_signature,
):
    prefix = "https://example.test/download/"
    monkeypatch.setattr(bundles, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(bundles, "PATCH_BUNDLES_DIR", tmp_path / "internal/cache/bundles")
    monkeypatch.setattr(bundles, "BUNDLE_METADATA", {})
    integration_repo = "https://api.github.com/repos/example/integrations"

    def handler(request):
        names = (integration_assets if request.url.path.endswith("/integrations/releases")
                 else ["patches.jar", "patches.jar.asc"])
        assets = [{"browser_download_url": prefix + name, "digest": name} for name in names]
        return httpx.Response(200, json=[{**release("v1"), "assets": assets}])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            repo = {"patches": REPO, "integration": integration_repo}
            assert await bundles.fetch_release_data(client, "demo-stable", repo)
            return await bundles.get_latest_release(
                client, integration_repo, False, required_extensions=(".apk",),
            )

    result = asyncio.run(run())
    metadata = bundles.BUNDLE_METADATA["demo-stable"]
    assert metadata["patches"]["signature_url"] == prefix + "patches.jar.asc"
    assert metadata["integrations"]["download_url"] == prefix + "integrations.apk"
    assert metadata["integrations"]["signature_url"] == (
        prefix + expected_signature if expected_signature else ""
    )
    assert result[3]["provider_digest"] == "integrations.apk"


def test_concurrent_variants_share_request() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        await asyncio.sleep(0)
        return httpx.Response(200, json=[release("v2-dev", True), release("v1")])

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            results = await asyncio.gather(
                bundles.get_latest_release(client, REPO, False, True),
                bundles.get_latest_release(client, REPO, False),
                bundles.get_latest_release(client, REPO, True),
            )
        assert [result[0] for result in results] == ["v2-dev", "v1", "v2-dev"]

    asyncio.run(run())
    assert len(requests) == 1


@pytest.mark.parametrize("status", [404, 410, 451])
def test_missing_repository_is_shared_without_retries(status: int) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            results = await asyncio.gather(
                bundles.fetch_release_data(client, "demo-latest", {"patches": REPO}),
                bundles.fetch_release_data(client, "demo-stable", {"patches": REPO}),
                bundles.fetch_release_data(client, "demo-dev", {"patches": REPO}),
            )
        assert results == [None, None, None]

    asyncio.run(run())
    assert len(requests) == 1
    bundles._sleep_with_backoff.assert_not_awaited()


@pytest.mark.parametrize("status", [404, 410, 451])
@pytest.mark.parametrize("retry,until", [
    ("7200", 7300), ("Thu, 01 Jan 1970 00:03:20 GMT", 200),
    ("0", None), ("invalid", None), ("Thu, 01 Jan 1970 00:00:30 GMT", None),
])
def test_missing_endpoint_respects_temporary_cooldown(monkeypatch, status, retry, until):
    monkeypatch.setattr(bundles.time, "time", lambda: 100)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"Retry-After": retry})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(httpx.HTTPStatusError) as error:
                await bundles._fetch_releases(client, REPO + "/releases")
            assert isinstance(error.value, bundles.UnavailableReleaseEndpoint) == (until is None)
            assert bundles.RELEASE_COOLDOWNS.get(bundles.release_origin(REPO)) == until

    asyncio.run(run())
    assert len(calls) == 1
    bundles._sleep_with_backoff.assert_not_awaited()


def test_unchanged_response_reuses_persisted_payload() -> None:
    requests: list[httpx.Request] = []
    bundles.RELEASE_CACHE[f"{REPO}/releases"] = {"etag": '"cached"', "releases": [release("v1")]}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(304)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await bundles.get_latest_release(client, REPO, False)
        assert result[0] == "v1"

    asyncio.run(run())
    assert len(requests) == 1
    assert requests[0].headers["If-None-Match"] == '"cached"'


@pytest.mark.parametrize("retry", ["7200", "Thu, 01 Jan 1970 02:01:40 GMT"])
def test_long_redirect_cooldown_defers_missing_release_endpoint(monkeypatch, retry):
    monkeypatch.setattr(bundles.time, "time", lambda: 100)
    calls = []

    async def unexpected_sleep(delay):
        pytest.fail(f"Unexpected delay: {delay}")

    monkeypatch.setattr(bundles.asyncio, "sleep", unexpected_sleep)

    def handler(request):
        calls.append(request.url)
        if len(calls) == 1:
            return httpx.Response(307, headers={"Location": "/renamed", "Retry-After": retry})
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="cooldown"):
                await bundles._fetch_releases(client, REPO + "/releases")
            with pytest.raises(ValueError, match="cooldown"):
                await bundles._get_with_retries(client, REPO + "/other", {})

    asyncio.run(run())
    assert len(calls) == 1
    assert bundles.RELEASE_COOLDOWNS[bundles.release_origin(REPO)] == 7300
    bundles._sleep_with_backoff.assert_not_awaited()


@pytest.mark.parametrize("retry,until", [
    ("20", 120), ("Thu, 01 Jan 1970 00:03:20 GMT", 200),
    ("0", None), ("invalid", None), ("Thu, 01 Jan 1970 00:00:30 GMT", None),
])
def test_redirect_waits_only_for_pending_cooldowns(monkeypatch, retry, until):
    clock = [100]
    calls = []
    monkeypatch.setattr(bundles.time, "time", lambda: clock[0])
    monkeypatch.setattr(bundles, "HTTP_SEMAPHORE", asyncio.Semaphore(1))
    monkeypatch.setattr(bundles, "MAX_RETRIES", 1)

    async def advance(delay):
        assert not bundles.HTTP_SEMAPHORE.locked()
        assert until is not None and clock[0] < until
        assert bundles.RELEASE_COOLDOWNS[bundles.release_origin(REPO)] == until
        clock[0] += delay

    monkeypatch.setattr(bundles.asyncio, "sleep", advance)

    def handler(request):
        calls.append((str(request.url), clock[0]))
        if len(calls) == 1:
            return httpx.Response(307, headers={"Location": "/renamed", "Retry-After": retry})
        return httpx.Response(200)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await bundles._get_with_retries(client, REPO, {})

    asyncio.run(run())
    assert calls == [(REPO, 100), ("https://api.github.com/renamed", until + 1 if until else 100)]
    assert bundles.RELEASE_COOLDOWNS.get(bundles.release_origin(REPO)) == until
    bundles._sleep_with_backoff.assert_not_awaited()


def test_redirected_release_etag_only_revalidates_its_original_resource():
    url = f"{REPO}/releases"
    first = url + "?per_page=100"
    renamed = url.replace("/patches/", "/renamed/")
    etag = '"revision-1"'
    checked = []
    target = renamed

    def handler(request):
        current = str(request.url)
        if request.headers.get("If-None-Match") == etag:
            checked.append(current)
        if current == first and target != first:
            return httpx.Response(301, headers={"Location": target})
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        return httpx.Response(200, json=[release(request.url.path)], headers={"ETag": etag})

    async def run():
        nonlocal target
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for target in (renamed, renamed, renamed.replace("/renamed/", "/moved/"), first):
                bundles.RELEASE_CACHE = bundles._load_release_cache()
                result = await bundles._fetch_releases(client, url)
                assert result == [release(httpx.URL(target).path)]

    asyncio.run(run())
    assert checked == [renamed]


def test_cleanup_keeps_continuation_pages_after_repository_rename():
    from scripts.source_cleanup import clean_release_pages

    url = f"{REPO}/releases"
    renamed = url.replace("/patches/", "/renamed/")
    second = renamed + "?page=2"

    def handler(request):
        if request.url.path == httpx.URL(url).path:
            return httpx.Response(301, headers={"Location": renamed})
        if str(request.url) == second:
            return httpx.Response(200, json=[release("v1")])
        return httpx.Response(
            200, json=[release("v2")], headers={"Link": f'<{second}>; rel="next"'},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [release("v2"), release("v1")]

    asyncio.run(run())
    clean_release_pages(bundles.RELEASE_CACHE_FILE.parent, {url})
    assert set(bundles._load_release_cache()) == {url, second}


@pytest.mark.parametrize("replacement_status", [200, 304])
def test_304_with_a_different_etag_cannot_relabel_cached_releases(replacement_status):
    url = f"{REPO}/releases"
    original = {
        "etag": 'W/"v1"', "releases": [release("v1")], "response_url": url + "?per_page=100",
    }
    bundles.RELEASE_CACHE[url] = original
    bundles._write_release_checkpoint(bundles.RELEASE_CACHE_FILE, {url: original})
    validators = []

    def handler(request):
        validator = request.headers.get("If-None-Match")
        validators.append(validator)
        if validator or replacement_status == 304:
            return httpx.Response(304, headers={"ETag": '"v2"'})
        return httpx.Response(200, headers={"ETag": '"v2"'}, json=[release("v2")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            if replacement_status == 304:
                with pytest.raises(ValueError, match="Unconditional"):
                    await bundles._fetch_releases(client, url)
            else:
                assert await bundles._fetch_releases(client, url) == [release("v2")]

    asyncio.run(run())
    assert validators == ['W/"v1"', None]
    expected = original if replacement_status == 304 else {
        "etag": '"v2"', "releases": [release("v2")], "response_url": url + "?per_page=100",
    }
    assert bundles._load_release_cache()[url] == expected


@pytest.mark.parametrize("damaged", ["release", "next_url"])
def test_unchanged_response_recovers_a_damaged_page_checkpoint(damaged):
    url = f"{REPO}/releases"
    old = {"etag": '"same"', "releases": [release("v1")]}
    if damaged == "release":
        old["releases"][0]["assets"] = [{"url": "/broken.rvp"}]
    else:
        old["next_url"] = url
    bundles.RELEASE_CACHE[url] = old
    validators = []

    def handler(request):
        validator = request.headers.get("If-None-Match")
        validators.append(validator)
        if validator:
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": '"same"'}, json=[release("v1")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [release("v1")]
            bundles.RELEASE_CACHE = bundles._load_release_cache()
            assert await bundles._fetch_releases(client, url) == [release("v1")]

    asyncio.run(run())
    assert validators == ['"same"', None, '"same"']


@pytest.mark.parametrize("damaged", ["releases", "next_url"])
def test_well_formed_checkpoint_damage_cannot_shorten_release_inventory(tmp_path, damaged):
    url = f"{REPO}/releases"
    second = f"{url}?page=2&per_page={bundles.RELEASE_PAGE_SIZE}"
    first_page = [release("v3"), release("v2")]
    second_page = [release("v1")]
    validators = []

    def handler(request):
        etag = request.headers.get("If-None-Match")
        is_second = request.url.params.get("page") == "2"
        validators.append((is_second, etag))
        if etag:
            return httpx.Response(304)
        if is_second:
            return httpx.Response(200, headers={"ETag": '"second"'}, json=second_page)
        return httpx.Response(200, headers={
            "ETag": '"first"', "Link": f'<{second}>; rel="next"',
        }, json=first_page)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            expected = first_page + second_page
            assert await bundles._fetch_releases(client, url) == expected
            first_path = next(
                path for path in (tmp_path / "release-pages").glob("*.json")
                if url in json.loads(path.read_bytes())
            )
            saved = json.loads(first_path.read_bytes())
            page = saved[url].get("page", saved[url])
            if damaged == "releases":
                page["releases"].pop()
            else:
                del page["next_url"]
            first_path.write_text(json.dumps(saved), encoding="utf-8")
            bundles.RELEASE_CACHE = bundles._load_release_cache()
            assert await bundles._fetch_releases(client, url) == expected

    asyncio.run(run())
    assert validators[:3] == [(False, None), (True, None), (False, None)]


@pytest.mark.parametrize("replacement_status", [200, 304])
def test_damaged_cache_recovery_stops_if_replacement_is_unusable(replacement_status):
    url = f"{REPO}/releases"
    old = {"etag": '"old"', "releases": [{"tag_name": "v1", "assets": "invalid"}]}
    bundles.RELEASE_CACHE[url] = old
    validators = []

    def handler(request):
        validators.append(request.headers.get("If-None-Match"))
        if len(validators) == 1 or replacement_status == 304:
            return httpx.Response(304)
        return httpx.Response(200, json=[{"tag_name": "v2", "assets": "invalid"}])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert validators == ['"old"', None]
    assert bundles.RELEASE_CACHE[url] == old


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("changed_tag", [False, True])
def test_overlapping_release_pages_cannot_replace_a_complete_inventory(cached, changed_tag):
    url = f"{REPO}/releases"
    second = url + "?page=2"
    first_page = [release("v3"), release("v2")]
    repeated = {**release("v2"), "body": "Older page copy"}
    if changed_tag:
        first_page[1]["id"] = repeated["id"] = 42
        repeated["tag_name"] = "renamed"
    overlap = [repeated, release("v1")]
    previous = {"etag": '"older"', "releases": overlap if cached else [release("v1")]}
    bundles.RELEASE_CACHE[second] = previous
    requests = []

    def handler(request):
        if request.url.params.get("page") != "2":
            return httpx.Response(200, json=first_page, headers={"Link": f'<{second}>; rel="next"'})
        validator = request.headers.get("If-None-Match")
        requests.append(validator)
        if cached and validator:
            return httpx.Response(304)
        return httpx.Response(200, json=overlap)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="repeated"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[second] == previous
    assert requests == (['"older"', None] if cached else ['"older"'])


@pytest.mark.parametrize("size_param", ["per_page", "limit"])
@pytest.mark.parametrize("cached", [False, True])
def test_full_linked_page_uses_its_own_size_without_pagination_headers(size_param, cached):
    url = f"{REPO}/releases"
    second = f"{url}?{size_param}=2&page=2&filter=all"
    rows = [release(f"v{i}") for i in range(5, 0, -1)]
    if cached:
        bundles.RELEASE_CACHE[second] = {"etag": '"saved"', "releases": rows[2:4]}
    requests = []

    def handler(request):
        number = int(request.url.params.get("page", "1"))
        requests.append((number, "if-none-match" in request.headers))
        if number == 1:
            return httpx.Response(200, json=rows[:2], headers={"Link": f'<{second}>; rel="next"'})
        assert request.url.params[size_param] == "2"
        assert request.url.params["filter"] == "all"
        if "if-none-match" in request.headers:
            return httpx.Response(304)
        return httpx.Response(200, json=rows[2:4] if number == 2 else rows[4:])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())
    expected = [(1, False), (2, True)] if cached else [(1, False)]
    assert requests == [*expected, (2, False), (3, False)]
    assert bundles._load_release_cache()[second]["next_url"] == str(
        httpx.URL(second).copy_set_param("page", "3")
    )


@pytest.mark.parametrize("project,order,valid", [
    ("team%2Fdemo", "desc", True), ("other%2Fdemo", "desc", False),
    ("team%2Fdemo", "asc", False),
])
def test_gitlab_last_link_echoes_project_and_sort_defaults(project, order, valid):
    url = "https://gitlab.com/api/v4/projects/team%2Fdemo/releases"
    last = f"{url}?id={project}&order_by=released_at&page=1&per_page=100&sort={order}"

    def handler(request):
        return httpx.Response(200, json=[release("v1")], headers={
            "Link": f'<{last}>; rel="last"', "X-Page": "1", "X-Total-Pages": "1",
            "X-Total": "1", "X-Next-Page": "",
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await bundles._fetch_releases(client, url)

    if valid:
        assert asyncio.run(run()) == [release("v1")]
    else:
        with pytest.raises(ValueError, match="no usable continuation"):
            asyncio.run(run())


def test_gitlab_last_link_must_preserve_requested_page_size():
    url = "https://gitlab.com/api/v4/projects/team%2Fdemo/releases"
    last = (
        f"{url}?id=team%2Fdemo&order_by=released_at&page=1&sort=desc"
    )

    def handler(request):
        assert request.url.params["per_page"] == "100"
        return httpx.Response(200, json=[release("v1")], headers={
            "Link": f'<{last}>; rel="last"', "X-Page": "1", "X-Total-Pages": "1",
            "X-Total": "1", "X-Next-Page": "",
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await bundles._fetch_releases(client, url)

    with pytest.raises(ValueError, match="no usable continuation"):
        asyncio.run(run())


def test_gitlab_next_link_cannot_switch_project_echo():
    url = "https://gitlab.com/api/v4/projects/team%2Fdemo/releases"
    next_url = f"{url}?id=other%2Fdemo&page=2&per_page=100"

    def handler(request):
        return httpx.Response(200, json=[release("v1")], headers={
            "Link": f'<{next_url}>; rel="next"', "X-Page": "1", "X-Total-Pages": "2",
            "X-Total": "1", "X-Next-Page": "2",
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await bundles._fetch_releases(client, url)

    with pytest.raises(ValueError, match="changed repository"):
        asyncio.run(run())


@pytest.mark.parametrize("status", [200, 304])
def test_last_link_alone_cannot_truncate_numbered_history(status):
    url = f"{REPO}/releases?per_page=2&page=1"
    releases = [release("v3"), release("v2"), release("v1")]
    bundles.RELEASE_CACHE[url] = {"etag": '"first"', "releases": releases[:1]}
    requested = []

    def handler(request):
        page = int(request.url.params["page"])
        requested.append(page)
        assert request.url.params["per_page"] == "2"
        code = status if page == 1 else 200
        return httpx.Response(code, json=[releases[page - 1]] if code == 200 else None,
                              headers={"Link": '<?per_page=2&page=3>; rel="last"'})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == releases

    asyncio.run(run())
    assert requested == [1, 2, 3]


@pytest.mark.parametrize("status", [200, 304])
def test_empty_next_header_does_not_hide_later_last_page(status):
    url = f"{REPO}/releases?page=1"
    first, last = release("v2"), release("v1")
    bundles.RELEASE_CACHE[url] = {"etag": '"first"', "releases": [first]}

    def handler(request):
        if request.url.params["page"] == "2":
            return httpx.Response(200, json=[last])
        return httpx.Response(status, json=[first] if status == 200 else None,
                              headers={"X-Next-Page": "", "Link": '<?page=2>; rel="last"'})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [first, last]

    asyncio.run(run())


@pytest.mark.parametrize("first_status", [200, 304])
@pytest.mark.parametrize("range_header", [
    {"X-Total-Pages": "3"}, {"Link": '<?page=3>; rel="last"'},
])
def test_page_range_preserves_history_without_next_link(first_status, range_header):
    url = f"{REPO}/releases?filter=all"
    rows = [release("v3"), release("v2"), release("v1")]
    bundles.RELEASE_CACHE[url] = {"etag": '"old"', "releases": rows[:1]}
    requested = []

    def handler(request):
        page = int(request.url.params.get("page", "1"))
        requested.append(page)
        assert request.url.params["filter"] == "all"
        headers = range_header if page == 1 else {}
        status = first_status if page == 1 else 200
        return httpx.Response(
            status, headers=headers, json=[rows[page - 1]] if status == 200 else None
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())
    assert requested == [1, 2, 3]


@pytest.mark.parametrize("changed_header", [
    {"X-Total-Pages": "2"}, {"Link": '<?page=2>; rel="last"'}, {"X-Total-Pages": "4"},
])
def test_changed_last_page_cannot_be_accepted_as_a_complete_inventory(changed_header):
    url = f"{REPO}/releases?page=1"

    def handler(request):
        page = request.url.params["page"]
        headers = {"X-Total-Pages": "3"} if page == "1" else changed_header
        return httpx.Response(200, headers=headers, json=[release("v" + page)])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="page count changed"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert url.replace("page=1", "page=2") not in bundles._load_release_cache()


@pytest.mark.parametrize("hint", ["total-pages", "last-link"])
@pytest.mark.parametrize("initial_pages", [1, 3])
def test_headerless_304_recovers_the_current_page_range(hint, initial_pages):
    url = f"{REPO}/releases?page=1"
    rows = [release(f"v{n}") for n in range(initial_pages + 1)]
    count = initial_pages
    requests = []

    def handler(request):
        page = int(request.url.params["page"])
        conditional = "If-None-Match" in request.headers
        requests.append((page, conditional))
        if conditional:
            return httpx.Response(304)
        headers = {}
        if page == 1:
            headers["ETag"] = '"unchanged"'
            if hint == "total-pages":
                headers["X-Total-Pages"] = str(count)
            else:
                headers["Link"] = f'<?page={count}>; rel="last"'
        return httpx.Response(200, json=[rows[page - 1]], headers=headers)

    async def run():
        nonlocal count
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows[:count]
            bundles.RELEASE_CACHE = bundles._load_release_cache()
            requests.clear()
            count += 1
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())
    assert requests == [(1, True), *((page, False) for page in range(1, count + 1))]


def test_changed_page_count_on_304_revalidates_before_accepting_the_inventory():
    url = f"{REPO}/releases?page=1"
    second = url.replace("page=1", "page=2")
    rows = [release(tag) for tag in ("v3", "v2", "v1")]
    bundles.RELEASE_CACHE[second] = {"etag": '"saved"', "releases": [rows[1]]}
    requests = []

    def handler(request):
        page = int(request.url.params["page"])
        conditional = "If-None-Match" in request.headers
        requests.append((page, conditional))
        if conditional:
            return httpx.Response(304, headers={"X-Total-Pages": "2"})
        return httpx.Response(200, headers={"X-Total-Pages": "3"}, json=[rows[page - 1]])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())
    assert requests == [(1, False), (2, True), (2, False), (3, False)]


@pytest.mark.parametrize("last_hint", ["cursor", "count", "repeated-count"])
@pytest.mark.parametrize("complete", [False, True])
def test_cursor_inventory_must_reach_advertised_last_page(last_hint, complete):
    url = f"{REPO}/releases"
    rows = [release(tag) for tag in ("v3", "v2", "v1")]

    def handler(request):
        cursor = request.url.params.get("cursor")
        if cursor is None:
            headers = {"Link": '<?cursor=middle>; rel="next"'}
            if last_hint == "cursor":
                headers["Link"] += ', <?cursor=last>; rel="last"'
            else:
                headers["X-Total-Pages"] = "3"
            return httpx.Response(200, headers=headers, json=rows[:1])
        if cursor == "middle":
            headers = {"Link": '<?cursor=last>; rel="next"'} if complete else {}
            if last_hint == "repeated-count":
                headers["X-Total-Pages"] = "3"
            return httpx.Response(200, headers=headers, json=rows[1:2])
        assert cursor == "last"
        return httpx.Response(200, json=rows[2:])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            if complete:
                assert await bundles._fetch_releases(client, url) == rows
            else:
                with pytest.raises(ValueError):
                    await bundles._fetch_releases(client, url)
                assert url + "?cursor=middle" not in bundles._load_release_cache()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["replace-last", "continue-past-last"])
def test_conflicting_last_cursor_preserves_the_checkpoint(change):
    url = f"{REPO}/releases"
    offending = "middle" if change == "replace-last" else "last"

    def handler(request):
        cursor = request.url.params.get("cursor")
        if cursor is None:
            first = "middle" if change == "replace-last" else "last"
            link = f'<?cursor={first}>; rel="next", <?cursor=last>; rel="last"'
        elif cursor == offending:
            link = ('<?cursor=middle>; rel="last"' if change == "replace-last"
                    else '<?cursor=extra>; rel="next"')
        else:
            pytest.fail("Discovery followed a continuation beyond the advertised last cursor")
        return httpx.Response(200, headers={"Link": link}, json=[release(cursor or "first")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert url + "?cursor=" + offending not in bundles._load_release_cache()


@pytest.mark.parametrize("cached", [False, True])
def test_path_cursor_reaches_the_exact_advertised_last_url(cached):
    url = f"{REPO}/releases"
    last = url + "/cursor/older"
    first, second = release("v2"), release("v1")
    if cached:
        bundles.RELEASE_CACHE[last] = {"etag": '"older"', "releases": [second]}
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if len(requests) == 1:
            link = f'<{last}>; rel="next", <{last}>; rel="last"'
            return httpx.Response(200, headers={"Link": link}, json=[first])
        assert request.headers.get("If-None-Match") == ('"older"' if cached else None)
        if cached:
            return httpx.Response(304)
        return httpx.Response(200, json=[second])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [first, second]

    asyncio.run(run())
    assert requests == [f"{url}?per_page={bundles.RELEASE_PAGE_SIZE}", last]


@pytest.mark.parametrize("cached", [False, True])
def test_full_final_cursor_page_does_not_invent_a_numbered_continuation(cached):
    url = f"{REPO}/releases"
    last_url = url + "?cursor=last"
    first = release("first")
    last = [release(f"older-{index}") for index in range(bundles.RELEASE_PAGE_SIZE)]
    if cached:
        bundles.RELEASE_CACHE[last_url] = {"etag": '"last"', "releases": last}
    requested = []

    def handler(request):
        requested.append((request.url.params.get("cursor"), request.headers.get("If-None-Match")))
        assert "page" not in request.url.params
        if request.url.params.get("cursor") is None:
            return httpx.Response(200, headers={"Link": '<?cursor=last>; rel="next"'}, json=[first])
        if request.headers.get("If-None-Match"):
            return httpx.Response(304)
        return httpx.Response(200, json=last)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [first, *last]

    asyncio.run(run())
    expected = [(None, None), ("last", '"last"'), ("last", None)] if cached else [
        (None, None), ("last", None),
    ]
    assert requested == expected
    assert "next_url" not in bundles.RELEASE_CACHE[last_url]


@pytest.mark.parametrize("skipped", [1, 2])
def test_numbered_redirect_cannot_skip_a_release_page(skipped):
    url = f"{REPO}/releases"
    previous = {"etag": '"complete"', "releases": [release("saved")]}
    skipped_url = url if skipped == 1 else url + "?page=2"
    bundles.RELEASE_CACHE[skipped_url] = previous

    def handler(request):
        page = int(request.url.params.get("page", "1"))
        if page == skipped:
            return httpx.Response(302, headers={"Location": "?page=3"})
        headers = {"X-Total-Pages": "3"}
        if page == 1:
            headers["Link"] = '<?page=2>; rel="next"'
        return httpx.Response(200, headers=headers, json=[release(f"v{page}")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="page"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[skipped_url] == previous


def test_redirect_to_already_seen_page_cannot_end_inventory():
    url = f"{REPO}/releases"
    first_request = None

    def handler(request):
        nonlocal first_request
        if first_request is None:
            first_request = str(request.url)
            return httpx.Response(200, json=[release("v2")], headers={
                "Link": '<?cursor=older>; rel="next"',
            })
        if request.url.params.get("cursor") == "older":
            return httpx.Response(302, headers={"Location": first_request})
        # The first page changed between requests, so the release IDs alone cannot detect it.
        return httpx.Response(200, json=[release("v3")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="page"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert url + "?cursor=older" not in bundles._load_release_cache()


@pytest.mark.parametrize("first_page", [1, 4])
def test_cursor_page_can_link_to_the_next_numbered_page(first_page):
    url = f"{REPO}/releases?page={first_page}"
    last_page = str(first_page + 2)
    rows = [release("v3"), release("v2"), release("v1")]

    def handler(request):
        if request.url.params.get("cursor") == "middle":
            return httpx.Response(200, json=rows[1:2], headers={
                "Link": f'<?page={last_page}>; rel="next"',
            })
        if request.url.params.get("page") == last_page:
            return httpx.Response(200, json=rows[2:])
        return httpx.Response(200, json=rows[:1], headers={
            "Link": '<?cursor=middle>; rel="next"', "X-Total-Pages": last_page,
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())


@pytest.mark.parametrize("relation", ["next", "last"])
def test_ambiguous_page_link_cannot_replace_checkpoint(relation):
    url = f"{REPO}/releases"
    previous = {"etag": '"complete"', "releases": [release("saved")]}
    bundles.RELEASE_CACHE[url] = previous

    def handler(request):
        if "page" in request.url.params:
            return httpx.Response(200, json=[release("wrong-page")])
        return httpx.Response(200, json=[release("v1")], headers={
            "Link": f'<?page=2&page=9>; rel="{relation}"',
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="page"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[url] == previous


@pytest.mark.parametrize("cached", [False, True])
def test_server_page_size_keeps_older_releases_after_a_capped_page(cached):
    url = "https://gitlab.com/api/v4/projects/team%2Fpatches/releases"
    rows = [release(f"v{number}") for number in range(5, 0, -1)]
    if cached:
        bundles.RELEASE_CACHE[url] = {"etag": '"saved"', "releases": rows[:2]}

    def handler(request):
        number = int(request.url.params.get("page", "1"))
        headers = {"X-Page": str(number)}
        if number == 1:
            headers["X-Per-Page"] = "2"
        if "if-none-match" in request.headers:
            return httpx.Response(304, headers=headers)
        return httpx.Response(200, headers=headers, json=rows[(number - 1) * 2:number * 2])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())


@pytest.mark.parametrize("cache_mode", ["fresh", "revalidated", "headerless-304"])
def test_numbered_pages_cannot_skip_releases_when_the_provider_changes_page_size(cache_mode):
    url = f"{REPO}/releases?per_page=100"
    second = url + "&page=2"
    rows = [release(f"v{n}") for n in range(5, 0, -1)]
    saved = {"etag": '"saved"', "releases": rows[3:], "reported_page_size": "3"}
    if cache_mode != "fresh":
        bundles.RELEASE_CACHE[second] = saved

    def handler(request):
        if request.url.params.get("page") is None:
            return httpx.Response(200, headers={"X-Per-Page": "2"}, json=rows[:2])
        # The larger offset skips v3 even though page numbers are consecutive.
        headers = {"X-Per-Page": "3"}
        if "If-None-Match" in request.headers:
            return httpx.Response(304, headers={} if cache_mode == "headerless-304" else headers)
        return httpx.Response(200, headers=headers, json=rows[3:])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="page size"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE.get(second) == (None if cache_mode == "fresh" else saved)


@pytest.mark.parametrize("parameter", ["per_page", "limit"])
def test_numbered_link_omitting_page_size_preserves_release_offsets(parameter):
    url = f"{REPO}/releases?{parameter}=2"
    rows = [release(f"v{number}") for number in range(5, 0, -1)]

    def handler(request):
        page = int(request.url.params.get("page", "1"))
        size = int(request.url.params.get(parameter, "3"))
        headers = {"Link": '<?page=2>; rel="next"'} if page == 1 else {}
        return httpx.Response(200, json=rows[(page - 1) * size:page * size], headers=headers)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())


@pytest.mark.parametrize("parameter", ["per_page", "limit"])
def test_short_numbered_page_keeps_the_confirmed_width_in_its_next_link(parameter):
    url = f"{REPO}/releases?{parameter}=100"
    rows = [release(f"v{number}") for number in range(5, 0, -1)]

    def handler(request):
        page = int(request.url.params.get("page", "1"))
        if page == 1:
            # The host selects two rows per page but omits one unpublished release.
            return httpx.Response(200, json=rows[:1], headers={
                "X-Per-Page": "2", "Link": '<?page=2>; rel="next"',
            })
        width = int(request.url.params.get(parameter, "3"))
        return httpx.Response(200, json=rows[(page - 1) * width:page * width])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [rows[0], *rows[2:]]

    asyncio.run(run())


def test_next_link_changing_numbered_page_size_cannot_skip_releases():
    url = f"{REPO}/releases?per_page=2"
    rows = [release(f"v{n}") for n in range(5, 0, -1)]

    def handler(request):
        if "page" in request.url.params:
            return httpx.Response(200, json=rows[3:])
        return httpx.Response(200, json=rows[:2], headers={
            "Link": '<?per_page=3&page=2>; rel="next"',
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="page size"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())


def write_older_checksummed_page(path, url, page, *, format_version=None):
    encoded = json.dumps([url, page], sort_keys=True, separators=(",", ":")).encode()
    entry = {"page": page, "sha256": hashlib.sha256(encoded).hexdigest()}
    if format_version is not None:
        entry["format_version"] = format_version
    bundles._dump_json_sync(path, {url: entry})


@pytest.mark.parametrize("older_checkpoint", [False, True])
def test_capped_page_survives_cache_reload_and_headerless_revalidation(
    monkeypatch, older_checkpoint
):
    url = "https://gitlab.com/api/v4/projects/team%2Fpatches/releases"
    rows = [release(f"v{number}") for number in range(5, 0, -1)]
    requested = []
    first_page_validators = []

    def handler(request):
        number = int(request.url.params.get("page", "1"))
        requested.append(number)
        if number == 1:
            validator = request.headers.get("If-None-Match")
            first_page_validators.append(validator)
            if validator:
                return httpx.Response(304)
        headers = {"X-Per-Page": "2", "ETag": '"first"'} if number == 1 else {}
        return httpx.Response(200, headers=headers, json=rows[(number - 1) * 2:number * 2])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows
            if older_checkpoint:
                saved = dict(bundles.RELEASE_CACHE[url])
                saved.pop("reported_page_size")
                filename = hashlib.sha256(url.encode()).hexdigest() + ".json"
                path = bundles.RELEASE_CACHE_FILE.parent / "release-pages" / filename
                write_older_checksummed_page(path, url, saved)
            for replacement in ("updated", "updated-again"):
                rows[2] = release(replacement)
                monkeypatch.setattr(bundles, "RELEASE_CACHE", bundles._load_release_cache())
                assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())
    assert requested == [1, 2, 3] * 3
    assert first_page_validators == [None, None if older_checkpoint else '"first"', '"first"']


def test_older_checksummed_page_without_continuation_recovers_capped_inventory():
    url = f"{REPO}/releases"
    rows = [release(f"v{number}") for number in range(5, 0, -1)]
    first = {"etag": '"first"', "releases": rows[:2]}
    write_older_checksummed_page(bundles.RELEASE_CACHE_FILE, url, first)
    validators = []

    def handler(request):
        page = int(request.url.params.get("page", "1"))
        if page == 1:
            validators.append(request.headers.get("If-None-Match"))
            if validators[-1]:
                return httpx.Response(304)
        return httpx.Response(200, json=rows[(page - 1) * 2:page * 2], headers={
            "X-Per-Page": "2", "ETag": '"first"',
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(2):
                bundles.RELEASE_CACHE = bundles._load_release_cache()
                assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())
    assert validators == [None, '"first"']


@pytest.mark.parametrize("header", ["X-Total", "X-Total-Count"])
@pytest.mark.parametrize("cached", [False, True])
def test_final_page_must_account_for_the_provider_release_total(header, cached):
    url = f"{REPO}/releases?per_page=2"
    second = url + "&page=2"
    first_page = [release("v4"), release("v3")]
    saved = {"etag": '"old"', "releases": [release("v2"), release("v1")]}
    bundles.RELEASE_CACHE[second] = saved
    validators = []

    def handler(request):
        if request.url.params.get("page") is None:
            return httpx.Response(200, json=first_page, headers={header: "4", "X-Next-Page": "2"})
        validators.append(request.headers.get("If-None-Match"))
        if cached and validators[-1]:
            # The new total conflicts with page one's, even though the body is unchanged.
            return httpx.Response(304, headers={header: "3", "X-Next-Page": ""})
        return httpx.Response(200, json=[release("v2")], headers={"X-Next-Page": ""})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="release total"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert validators == (['"old"', None] if cached else ['"old"'])
    assert bundles.RELEASE_CACHE[second] == saved


@pytest.mark.parametrize("cached", [False, True])
def test_release_total_confirms_a_full_last_page(cached):
    url = f"{REPO}/releases?per_page=2"
    rows = [release("v2"), release("v1")]
    if cached:
        bundles.RELEASE_CACHE[url] = {"etag": '"valid"', "releases": rows}

    def handler(request):
        assert str(request.url) == url
        assert ("If-None-Match" in request.headers) == cached
        headers = {"X-Total": "2"}
        return httpx.Response(304, headers=headers) if cached else httpx.Response(
            200, headers=headers, json=rows
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())


def test_failed_inventory_keeps_total_validation_after_cache_reload(monkeypatch):
    url = f"{REPO}/releases?per_page=2"
    validators = []

    def handler(request):
        if "page" in request.url.params:
            return httpx.Response(200, json=[release("v2")], headers={"X-Next-Page": ""})
        validators.append(request.headers.get("If-None-Match"))
        if validators[-1]:
            return httpx.Response(304)
        return httpx.Response(200, json=[release("v4"), release("v3")], headers={
            "ETag": '"first"', "X-Total": "4", "X-Next-Page": "2",
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(2):
                with pytest.raises(ValueError, match="release total"):
                    await bundles._fetch_releases(client, url)
                monkeypatch.setattr(bundles, "RELEASE_CACHE", bundles._load_release_cache())

    asyncio.run(run())
    assert validators == [None, '"first"', None]


def test_response_for_wrong_page_preserves_checkpoint():
    url = f"{REPO}/releases"
    old = {"etag": '"old"', "releases": [release("saved")]}
    bundles.RELEASE_CACHE[url] = old

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"X-Page": "2"}, json=[release("older")],
        ))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(ValueError, match="page"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[url] == old


def test_zero_total_pages_accepts_an_empty_inventory():
    url = f"{REPO}/releases"

    async def run():
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, headers={"X-Total-Pages": "0"}, json=[])
        )
        async with httpx.AsyncClient(transport=transport) as client:
            assert await bundles._fetch_releases(client, url) == []

    asyncio.run(run())


@pytest.mark.parametrize("headers", [
    {"X-Next-Page": "unknown"}, {"X-Total-Pages": "unknown"}, {"X-Total-Pages": "0"},
    {"Link": '<?page=1>; rel="last"', "X-Total-Pages": "3"},
    {"Link": '<?per_page=100>; rel="last"', "X-Total-Pages": "3"},
])
def test_invalid_numbered_continuation_preserves_previous_checkpoint(headers):
    url = f"{REPO}/releases"
    old = {"etag": '"old"', "releases": [release("v1")]}
    bundles.RELEASE_CACHE[url] = old

    def handler(request):
        if request.url.params.get("page"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, headers=headers, json=[release("v2")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[url] == old


def test_conflicting_published_copies_of_a_tag_cannot_be_checkpointed():
    url = f"{REPO}/releases"
    page = [{**release("v2"), "id": 1}, {**release("v2", prerelease=True), "id": 2}]

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=page))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(ValueError, match="repeated"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert url not in bundles._load_release_cache()


def test_cached_next_page_cannot_skip_intervening_releases():
    url = f"{REPO}/releases?page=1"
    first, middle, last = (release(tag) for tag in ("v3", "v2", "v1"))
    bundles.RELEASE_CACHE[url] = {
        "etag": '"old"', "releases": [first], "next_url": url.replace("page=1", "page=3"),
    }
    requested = []

    def handler(request):
        page = int(request.url.params["page"])
        requested.append(page)
        if request.headers.get("If-None-Match"):
            return httpx.Response(304)
        rows = [first, middle, last]
        return httpx.Response(200, json=[rows[page - 1]], headers={
            "X-Next-Page": str(page + 1) if page < len(rows) else "",
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [first, middle, last]

    asyncio.run(run())
    assert requested == [1, 1, 2, 3]


def test_cached_continuation_for_another_repository_requires_revalidation():
    url = f"{REPO}/releases"
    wrong = url.replace("/example/", "/unrelated/") + "?page=2"
    bundles.RELEASE_CACHE[url] = {"etag": '"old"', "releases": [release("v2")], "next_url": wrong}
    requests = []

    def handler(request):
        requests.append(request)
        if request.headers.get("If-None-Match"):
            return httpx.Response(304)
        if str(request.url) == wrong:
            return httpx.Response(200, json=[release("unrelated")])
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[release("v1")])
        return httpx.Response(200, json=[release("v2")], headers={"X-Next-Page": "2"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [release("v2"), release("v1")]

    asyncio.run(run())
    assert len(requests) == 3
    assert all(str(request.url) != wrong for request in requests)


@pytest.mark.parametrize("query", ["per_page=3&channel=all", "per_page=2&channel=stable"])
def test_cached_numbered_continuation_preserves_inventory_query(query):
    endpoint = f"{REPO}/releases"
    url = endpoint + "?per_page=2&channel=all"
    rows = [release(tag) for tag in ("v3", "v2", "v1")]
    bundles.RELEASE_CACHE[url] = {
        "etag": '"saved"', "releases": rows[:2], "next_url": f"{endpoint}?{query}&page=2",
    }

    def handler(request):
        if "if-none-match" in request.headers:
            return httpx.Response(304)
        if "page" not in request.url.params:
            return httpx.Response(200, json=rows[:2], headers={"X-Next-Page": "2"})
        assert request.url.params["per_page"] == "2"
        assert request.url.params["channel"] == "all"
        return httpx.Response(200, json=rows[2:])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == rows

    asyncio.run(run())


@pytest.mark.parametrize("cached_query", [
    "cursor=wrong&channel=stable", "page=opaque&channel=all", "page=2&page=8&channel=all",
])
def test_ambiguous_cached_continuation_is_confirmed_by_provider(cached_query):
    endpoint = f"{REPO}/releases"
    url = endpoint + "?channel=all"
    stale = endpoint + "?" + cached_query
    confirmed = endpoint + "?cursor=older"
    first, last = release("v2"), release("v1")
    bundles.RELEASE_CACHE[url] = {"etag": '"saved"', "releases": [first], "next_url": stale}
    requested = []

    def handler(request):
        requested.append(str(request.url))
        if request.headers.get("If-None-Match"):
            return httpx.Response(304)
        if str(request.url) == url:
            return httpx.Response(200, json=[first], headers={"Link": f'<{confirmed}>; rel="next"'})
        return httpx.Response(200, json=[last] if str(request.url) == confirmed else [])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [first, last]

    asyncio.run(run())
    assert requested == [url, url, confirmed]
    assert bundles._load_release_cache()[url]["next_url"] == confirmed


def test_cached_overlap_can_recover_without_losing_an_older_release():
    url = f"{REPO}/releases"
    second = url + "?per_page=100&page=2"
    bundles.RELEASE_CACHE[second] = {"etag": '"old"', "releases": [release("v1"), release("v2")]}
    validators = []

    def handler(request):
        if request.url.params.get("page") is None:
            return httpx.Response(200, json=[release("v2")], headers={"X-Next-Page": "2"})
        validators.append(request.headers.get("If-None-Match"))
        if validators[-1]:
            return httpx.Response(304)
        return httpx.Response(200, json=[release("v1")], headers={"ETag": '"current"'})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [release("v2"), release("v1")]

    asyncio.run(run())
    assert validators == ['"old"', None]
    assert bundles._load_release_cache()[second] == {
        "etag": '"current"', "releases": [release("v1")], "response_url": second,
    }


def test_invalid_pagination_preserves_previous_checkpoint():
    url = f"{REPO}/releases"
    old = {"etag": '"old"', "releases": [release("v1")]}
    old["response_url"] = url + "?per_page=100"
    bundles.RELEASE_CACHE[url] = old
    bundles._write_release_checkpoint(bundles.RELEASE_CACHE_FILE, {url: old})

    def handler(request):
        return httpx.Response(200, headers={"link": f'<{url}>; rel="next"'},
                              json=[release("v2")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="Cyclic"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[url] == old
    assert bundles._load_release_cache()[url] == old


@pytest.mark.parametrize("header", [{"Link": '<?cursor=older>; rel="next"'}, {"X-Next-Page": "2"}])
def test_revalidation_follows_and_persists_changed_pagination(header):
    url = f"{REPO}/releases?filter=stable&filter=legacy&flag="
    first, last = release("v2"), release("v1")
    bundles.RELEASE_CACHE[url] = {"etag": '"old"', "releases": [first]}
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(304, headers={**header, "ETag": 'W/"old"'})
        if "X-Next-Page" in header:
            assert request.url.params.get_list("filter") == ["stable", "legacy"]
            assert request.url.params["flag"] == ""
            assert request.url.params["page"] == "2"
        else:
            assert request.url.params["cursor"] == "older"
        return httpx.Response(200, json=[last])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [first, last]

    asyncio.run(run())
    assert len(requests) == 2
    assert bundles._load_release_cache()[url] == {
        "etag": 'W/"old"', "releases": [first], "next_url": str(requests[1].url),
        "reported_page_size": None, "response_url": url,
    }


@pytest.mark.parametrize("status", [200, 304])
@pytest.mark.parametrize("last_link", ["", ', <?page=2>; rel="last"'])
def test_final_page_links_supersede_inferred_or_cached_next_page(status, last_link):
    url = f"{REPO}/releases?page=2"
    page = [release(f"v{i}") for i in range(100)]
    etag = '"new"' if status == 200 else '"old"'
    bundles.RELEASE_CACHE[url] = {
        "etag": '"old"', "releases": page, "next_url": f"{REPO}/releases?page=3",
    }
    requests = []

    def handler(request):
        requests.append(str(request.url))
        assert str(request.url) == url
        return httpx.Response(status, json=page if status == 200 else None, headers={
            "ETag": etag, "Link": '<?page=1>; rel="prev", <?page=1>; rel="first"' + last_link,
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == page

    asyncio.run(run())
    assert requests == [url]
    assert bundles._load_release_cache()[url] == {
        "etag": etag, "releases": page, "response_url": url,
        **({"reported_page_range": True} if last_link else {}),
    }


@pytest.mark.parametrize(("field", "value"), [
    ("draft", "false"), ("upcoming_release", "false"), ("prerelease", "false"),
    ("assets", {"count": 1}), ("digest", {"value": "broken"}),
    ("id", {}), ("id", False), ("id", "  "), ("tag_name", "  "),
    ("body", {"text": "broken"}), ("description", ["broken"]), ("created_at", {}),
    ("published_at", 42), ("released_at", []), ("updated_at", False),
    ("name", ["Unexpected"]), ("target_commitish", {"branch": "main"}),
])
def test_invalid_release_fields_preserve_previous_inventory(field, value):
    url = f"{REPO}/releases"
    old = {"etag": '"old"', "releases": [release("v1")]}
    bundles.RELEASE_CACHE[url] = old
    row = release("v2")
    if field == "digest":
        row["assets"][0][field] = value
    else:
        row[field] = value

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[row]))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(ValueError):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[url] == old
    assert not (bundles.RELEASE_CACHE_FILE.parent / "release-pages").exists()


def test_nonfinite_asset_metadata_preserves_previous_inventory():
    url = f"{REPO}/releases"
    old = {"etag": '"old"', "releases": [release("v1")]}
    bundles.RELEASE_CACHE[url] = old
    row = release("v2")
    row["assets"][0]["size"] = 1
    # A JSON number outside the float range decodes as infinity in Python.
    payload = json.dumps([row]).replace('"size": 1', '"size": 1e400')

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(ValueError):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[url] == old
    assert not (bundles.RELEASE_CACHE_FILE.parent / "release-pages").exists()


@pytest.mark.parametrize("headerless", [False, True])
def test_full_page_revalidation_requires_current_end_or_continuation(headerless):
    url = f"{REPO}/releases"
    page = [release(f"v{i}") for i in range(100)]
    older = release("older")
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[older])
        if request.headers.get("If-None-Match"):
            return httpx.Response(304, headers={} if headerless else {"X-Next-Page": ""})
        following = "" if len(requests) == 1 else "2"
        return httpx.Response(200, headers={"ETag": '"same"', "X-Next-Page": following}, json=page)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == page
            bundles.RELEASE_CACHE = bundles._load_release_cache()
            expected = [*page, older] if headerless else page
            assert await bundles._fetch_releases(client, url) == expected

    asyncio.run(run())
    assert len(requests) == (4 if headerless else 2)


@pytest.mark.parametrize("incomplete", [{}, {"next_url": None}])
def test_full_cached_page_without_continuation_recovers_remaining_history(incomplete):
    url = f"{REPO}/releases"
    first = [release(f"v{i}") for i in range(100)]
    last = release("older")
    bundles.RELEASE_CACHE[url] = {"etag": '"same"', "releases": first, **incomplete}
    requests = []

    def handler(request):
        requests.append(request)
        if request.headers.get("If-None-Match"):
            return httpx.Response(304)
        if request.url.params.get("cursor") == "older":
            return httpx.Response(200, json=[last])
        return httpx.Response(200, json=first, headers={
            "ETag": '"same"', "Link": f'<{url}?cursor=older>; rel="next"',
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == [*first, last]

    asyncio.run(run())
    assert len(requests) == 3
    assert bundles._load_release_cache()[url]["next_url"] == url + "?cursor=older"


@pytest.mark.parametrize("url,document", [
    (bundles.REVANCED_HISTORY_URL, []),
    (bundles.RESEAM_HISTORY_URL, {"bundle": {}, "releases": []}),
])
@pytest.mark.parametrize("first_status", [200, 304])
@pytest.mark.parametrize("pagination", [
    {"Link": '<?page=2>; rel="next"'},
    {"Link": '<?page=2>; rel="last"'},
    {"Link": '<?page=1>; rel="prev"'},
    {"X-Next-Page": "2"},
    {"X-Total-Pages": "2"},
])
def test_partial_official_inventory_preserves_checkpoint(url, document, first_status, pagination):
    saved = {url: {"etag": '"previous"', "releases": [release("v1")], "response_url": url}}
    bundles._write_release_checkpoint(bundles.RELEASE_CACHE_FILE, saved)
    bundles.RELEASE_CACHE.update(saved)
    validators = []

    def handler(request):
        assert str(request.url) == url
        validators.append(request.headers.get("if-none-match"))
        if len(validators) == 1 and first_status == 304:
            return httpx.Response(304, headers=pagination)
        return httpx.Response(200, headers=pagination, json=document)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="single-document"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert validators == (['"previous"', None] if first_status == 304 else ['"previous"'])
    assert bundles.RELEASE_CACHE == bundles._load_release_cache() == saved


def test_official_inventory_recovers_with_a_complete_unconditional_response():
    url = bundles.REVANCED_HISTORY_URL
    bundles.RELEASE_CACHE[url] = {"etag": '"previous"', "releases": [release("old")]}
    document = [
        {"version": str(i), "created_at": "2026-01-01", "download_url": f"https://test/{i}.rvp"}
        for i in range(101)
    ]
    validators = []

    def handler(request):
        assert str(request.url) == url
        validators.append(request.headers.get("if-none-match"))
        if validators[-1]:
            return httpx.Response(304, headers={"Link": '<?page=2>; rel="next"'})
        return httpx.Response(200, json=document, headers={"ETag": '"complete"'})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            rows = await bundles._fetch_releases(client, url)
            assert len(rows) == len(document)
            assert rows[-1]["tag_name"] == "v100"

    asyncio.run(run())
    assert validators == ['"previous"', None]
    assert bundles._load_release_cache()[url]["etag"] == '"complete"'


@pytest.mark.parametrize("route", ["named", "numeric-to-named", "numeric-to-numeric"])
@pytest.mark.parametrize("page_suffix", ["", "/cursor/older"])
def test_live_continuation_cannot_mix_repositories(route, page_suffix):
    url = "https://gitlab.com/api/v4/projects/team%2Fexample/releases"
    numeric = "https://gitlab.com/api/v4/projects/123/releases?page=2"
    via_numeric_page = route != "named"
    unrelated = url.replace("team%2Fexample", "team%2Funrelated")
    unrelated += "?page=3" if via_numeric_page else "?page=2"
    if route == "numeric-to-numeric":
        unrelated = numeric.replace("/123/", "/456/").replace("page=2", "page=3")
    unrelated = unrelated.replace("/releases?", f"/releases{page_suffix}?")
    requests = []

    def handler(request):
        requests.append(request.url)
        if str(request.url) == unrelated:
            return httpx.Response(200, json=[release("unrelated")])
        is_numeric = str(request.url) == numeric
        following = numeric if via_numeric_page and not is_numeric else unrelated
        tag = "v1" if is_numeric else "v2"
        return httpx.Response(
            200, headers={"Link": f'<{following}>; rel="next"'}, json=[release(tag)],
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="pagination changed repository"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert len(requests) == (2 if via_numeric_page else 1)
    assert unrelated not in bundles._load_release_cache()


@pytest.mark.parametrize("redirect", [False, True])
def test_non_release_collection_cannot_finish_an_inventory(redirect):
    url = f"{REPO}/releases"
    issues = f"{REPO}/issues"
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            if redirect:
                return httpx.Response(302, headers={"Location": issues})
            return httpx.Response(
                200, json=[release("v1")], headers={"Link": f'<{issues}>; rel="next"'}
            )
        return httpx.Response(200, json=[])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="releases endpoint"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert url not in bundles._load_release_cache()


@pytest.mark.parametrize("authority", [None, "gitlab.com", "GITLAB.COM:443"])
def test_gitlab_accepts_numeric_project_pagination(authority):
    url = "https://gitlab.com/api/v4/projects/team%2Fexample/releases"
    following = "https://gitlab.com/api/v4/projects/123/releases?page=2"
    last = following.replace("page=2", "page=3")
    link = "/api/v4/projects/123/releases?page=2"
    if authority:
        link = "https://" + authority + link
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json=[release("v3")], headers={
                "Link": f'<{link}>; rel="next", <{last}>; rel="last"',
            })
        return httpx.Response(200, json=[release("v2" if str(request.url) == following else "v1")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            expected = [release(version) for version in ("v3", "v2", "v1")]
            assert await bundles._fetch_releases(client, url) == expected

    asyncio.run(run())
    assert [str(request.url) for request in requests[1:]] == [following, last]


def test_id_only_release_stays_in_inventory_without_displacing_tagged_channel():
    untagged = {"id": 10, "published_at": "2026-10-08", "assets": release("unused")["assets"]}
    page = [untagged, release("v1")]

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=page))
        async with httpx.AsyncClient(transport=transport) as client:
            result = await bundles.get_latest_release(client, REPO, False)
            assert result[0] == "v1"
            assert await bundles.RELEASE_REQUESTS[f"{REPO}/releases"] == page

    asyncio.run(run())


@pytest.mark.parametrize("etag", ["*", '"one", "two"', '"non-ascii-\u2603"', '"line\nbreak"'])
def test_unusable_etag_gets_an_unconditional_refresh(etag):
    url = f"{REPO}/releases"
    cached = {url: {"etag": etag, "releases": [], "response_url": url + "?per_page=100"}}
    bundles._write_release_checkpoint(bundles.RELEASE_CACHE_FILE, cached)
    bundles.RELEASE_CACHE = bundles._load_release_cache()
    current = [release("v2")]
    validators = []

    def handler(request):
        validator = request.headers.get("If-None-Match")
        validators.append(validator)
        if validator:
            return httpx.Response(304)
        return httpx.Response(200, json=current, headers={"ETag": 'W/"current"'})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == current
            assert await bundles._fetch_releases(client, url) == current

    asyncio.run(run())
    assert validators == [None, 'W/"current"']
    assert bundles._load_release_cache()[url] == {
        "etag": 'W/"current"', "releases": current, "response_url": url + "?per_page=100",
    }


@pytest.mark.parametrize("status", [202, 206])
def test_incomplete_success_response_preserves_release_checkpoint(status):
    url = f"{REPO}/releases"
    previous = {url: {
        "etag": '"old"', "releases": [release("v1"), release("v2")],
        "response_url": url + "?per_page=100",
    }}
    bundles._write_release_checkpoint(bundles.RELEASE_CACHE_FILE, previous)
    bundles.RELEASE_CACHE = bundles._load_release_cache()

    async def run():
        transport = httpx.MockTransport(
            lambda request: httpx.Response(status, json=[release("v2")])
        )
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(ValueError, match=str(status)):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert bundles.RELEASE_CACHE == bundles._load_release_cache() == previous


def test_changed_response_refreshes_etag_and_payload() -> None:
    bundles.RELEASE_CACHE[f"{REPO}/releases"] = {"etag": '"old"', "releases": [release("v1")]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["If-None-Match"] == '"old"'
        return httpx.Response(200, headers={"ETag": '"new"'}, json=[release("v2")])

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await bundles.get_latest_release(client, REPO, False)
        assert result[0] == "v2"

    asyncio.run(run())
    assert bundles.RELEASE_CACHE[f"{REPO}/releases"] == {
        "etag": '"new"',
        "releases": [release("v2")],
        "response_url": f"{REPO}/releases?per_page=100",
    }


def test_transient_error_is_retried() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503 if len(requests) == 1 else 200, json=[])

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await bundles._get_with_retries(client, REPO, {})
        assert result.status_code == 200

    asyncio.run(run())
    assert len(requests) == 2
    bundles._sleep_with_backoff.assert_awaited_once_with(0, None)


def test_exhausted_retries_preserve_http_error_without_final_sleep() -> None:
    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503))
        ) as client:
            with pytest.raises(httpx.HTTPStatusError) as error:
                await bundles._get_with_retries(client, REPO, {})
        assert error.value.response.status_code == 503

    asyncio.run(run())
    assert bundles._sleep_with_backoff.await_count == bundles.MAX_RETRIES - 1


@pytest.mark.parametrize(
    ("status", "headers", "body", "resume_at"),
    [
        (403, {"Retry-After": "20"}, "", 120),
        (403, {"Retry-After": "Thu, 01 Jan 1970 00:03:20 GMT"}, "", 200),
        (429, {"Retry-After": "Thu, 01 Jan 1970 00:03:20 GMT"}, "", 200),
        (503, {"Retry-After": "Thu, 01 Jan 1970 00:03:20 GMT"}, "", 200),
        (503, {"Retry-After": "invalid"}, "", None),
        (
            403,
            {
                "Retry-After": "Thu, 01 Jan 1970 00:03:20 GMT",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "300",
            },
            "",
            300,
        ),
        (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "150"}, "", 150),
        (403, {}, "You have exceeded a secondary rate limit.", 160),
        (
            403,
            {"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "3600", "Retry-After": "20"},
            "",
            120,
        ),
        (
            403,
            {"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "3600"},
            "You have exceeded a secondary rate limit.",
            160,
        ),
        (429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "3600"}, "", 3600),
        (
            429,
            {"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "3600", "Retry-After": "20"},
            "",
            120,
        ),
        (
            403,
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "150", "Retry-After": "20"},
            "",
            150,
        ),
    ],
)
def test_rate_limit_waits_for_server(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    body: str,
    resume_at: int | None,
) -> None:
    clock = [100]
    monkeypatch.setattr(bundles.time, "time", lambda: clock[0])

    async def advance(_attempt, reset_at=None):
        if reset_at is not None:
            clock[0] = max(clock[0], reset_at + 1)

    bundles._sleep_with_backoff.side_effect = advance
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return (
            httpx.Response(status, headers=headers, text=body)
            if len(requests) == 1
            else (httpx.Response(200))
        )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await bundles._get_with_retries(client, REPO, {})

    asyncio.run(run())
    bundles._sleep_with_backoff.assert_awaited_once_with(0, resume_at)


@pytest.mark.parametrize("headers", [
    {"Retry-After": "3601"},
    {"Retry-After": "3601", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9" * 20},
    {"Retry-After": str(2**63 - 100), "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "3701"},
])
def test_long_cooldown_defers_same_host_without_waiting(monkeypatch, headers):
    clock = [100]
    calls = []
    monkeypatch.setattr(bundles.time, "time", lambda: clock[0])

    async def unexpected_sleep(delay):
        pytest.fail(f"Unexpected delay: {delay}")

    monkeypatch.setattr(bundles.asyncio, "sleep", unexpected_sleep)

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(429, headers=headers)
        return httpx.Response(200)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await bundles._get_with_retries(client, REPO + "/a", {})
            with pytest.raises(ValueError, match="cooldown"):
                await bundles._get_with_retries(client, REPO + "/b", {})
            await bundles._get_with_retries(client, "https://gitlab.com/unrelated", {})
            clock[0] = 3702
            await bundles._get_with_retries(client, REPO + "/c", {})

    asyncio.run(run())
    assert [path.rsplit("/", 1)[-1] for path in calls] == ["a", "unrelated", "c"]
    bundles._sleep_with_backoff.assert_not_awaited()


@pytest.mark.parametrize("header", ["Retry-After", "X-RateLimit-Reset"])
def test_oversized_retry_headers_do_not_fail_discovery(monkeypatch, header):
    monkeypatch.setattr(bundles.time, "time", lambda: 100)
    headers = {header: "9" * 5000, "X-RateLimit-Remaining": "0"}
    for status in (200, 429):
        assert bundles._retry_policy(httpx.Response(status, headers=headers), 0) == (False, None)
    paired = {"Retry-After": "20", "X-RateLimit-Reset": "120", **headers}
    assert bundles._retry_policy(httpx.Response(429, headers=paired), 0) == (True, 120)
    headers[header] = "0" * 5000 + ("20" if header == "Retry-After" else "120")
    assert bundles._retry_policy(httpx.Response(429, headers=headers), 0) == (True, 120)


@pytest.mark.parametrize(
    "payload", [None, [], {"url": "etag-only"}, {"url": {"etag": "x", "releases": [None]}}]
)
def test_invalid_cache_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    cache_path = tmp_path / "release_cache.json"
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(bundles, "RELEASE_CACHE_FILE", cache_path)

    assert bundles._load_release_cache() == {}


@pytest.mark.parametrize("legacy_store", ["aggregate", "page"])
@pytest.mark.parametrize("format_version", [None, 2, 3])
def test_legacy_cache_requires_a_fresh_download_before_using_its_etag(
    tmp_path, legacy_store, format_version
):
    url = f"{REPO}/releases"
    fresh = [release("v2"), release("v1")]
    saved = {url: {"etag": '"saved"', "releases": fresh[:1]}}
    if legacy_store == "aggregate":
        path = bundles.RELEASE_CACHE_FILE
    else:
        path = tmp_path / "release-pages" / (hashlib.sha256(url.encode()).hexdigest() + ".json")
    if format_version is not None:
        page = {**saved[url], "reported_page_size": "100", "response_url": url + "?per_page=100"}
        write_older_checksummed_page(path, url, page, format_version=format_version)
    else:
        bundles._dump_json_sync(path, saved)
    bundles.RELEASE_CACHE = bundles._load_release_cache()
    validators = []

    def handler(request):
        etag = request.headers.get("If-None-Match")
        validators.append(etag)
        if etag:
            return httpx.Response(304)
        return httpx.Response(200, json=fresh, headers={"ETag": '"saved"'})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await bundles._fetch_releases(client, url) == fresh
            bundles.RELEASE_CACHE = bundles._load_release_cache()
            assert await bundles._fetch_releases(client, url) == fresh

    asyncio.run(run())
    assert validators == [None, '"saved"']


@pytest.mark.parametrize("legacy", [False, True])
def test_cache_survives_another_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool,
) -> None:
    cache_path = tmp_path / "release_cache.json"
    url = f"{REPO}/releases"
    cached = {url: {"etag": '"saved"', "releases": [release("v1")]}}
    monkeypatch.setattr(bundles, "RELEASE_CACHE_FILE", cache_path)
    if legacy:
        bundles._dump_json_sync(cache_path, cached)
        cached[url]["etag"] = ""
    else:
        cached[url]["response_url"] = url + "?per_page=100"
        bundles._write_release_checkpoint(cache_path, cached)

    assert bundles._load_release_cache() == cached


def test_discovery_cooldown_defers_metadata_on_the_same_api_origin(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(bundles.__file__).parent))
    from scripts import refresh_source_metadata as metadata

    source = "https://github.com/example/patches"
    other = "https://gitlab.com/example/other"
    inventory = {"demo": {"patches": source}, "other": {"patches": other}}
    path = tmp_path / "config/sources.json"
    path.parent.mkdir()
    path.write_text(json.dumps(inventory), encoding="utf-8")
    cache = tmp_path / "internal/cache"
    monkeypatch.setattr(bundles, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(bundles, "BUNDLE_SOURCES_PATH", path)
    monkeypatch.setattr(bundles, "PATCH_BUNDLES_DIR", cache / "bundles")
    monkeypatch.setattr(bundles, "METADATA_PATH", cache / "bundle-run-metadata.json")
    monkeypatch.setattr(bundles.time, "time", lambda: 100)

    limited = True

    def releases(request):
        if limited and request.url.host == "api.github.com":
            return httpx.Response(429, headers={"Retry-After": "7200"})
        return httpx.Response(200, json=[])

    monkeypatch.setattr(
        bundles, "AsyncClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(releases), **kwargs),
    )
    assert asyncio.run(bundles.main()) == 0
    # The metadata subprocess has no access to discovery's in-memory map.
    bundles.RELEASE_COOLDOWNS.clear()
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={})

    now = bundles.datetime.fromtimestamp(100, bundles.UTC)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client, now=now, limit=1)
    assert calls == ["gitlab.com"]
    assert result[source] == {}
    assert result[other]["http_status"] == 200
    handoff = tmp_path / "internal/provider-cooldowns.json"
    assert json.loads(handoff.read_bytes()) == {"https://api.github.com:443": 7300}

    limited = False
    assert asyncio.run(bundles.main()) == 0
    assert not handoff.exists()


def test_main_revalidates_releases_on_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources_path = tmp_path / "sources.json"
    sources_path.write_text(
        json.dumps(
            {
                "demo-latest": {"patches": REPO, "latest": True},
                "demo-stable": {"patches": REPO},
                "demo-dev": {"patches": REPO, "prerelease": True},
            }
        ),
        encoding="utf-8",
    )
    cache_path = tmp_path / "cache.json"
    metadata_path = tmp_path / "metadata.json"
    monkeypatch.setattr(bundles, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(bundles, "PATCH_BUNDLES_DIR", tmp_path / "patch-bundles")
    monkeypatch.setattr(bundles, "BUNDLE_SOURCES_PATH", sources_path)
    monkeypatch.setattr(bundles, "RELEASE_CACHE_FILE", cache_path)
    monkeypatch.setattr(bundles, "METADATA_PATH", metadata_path)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.headers.get("If-None-Match") == '"saved"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            headers={"ETag": '"saved"'},
            json=[
                release("v2-dev", True),
                release("v1"),
            ],
        )

    monkeypatch.setattr(
        bundles,
        "AsyncClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs),
    )

    async def run() -> None:
        assert await bundles.main() == 0
        # Reload the saved file to simulate a fresh process on another runner.
        bundles.RELEASE_CACHE = bundles._load_release_cache()
        assert await bundles.main() == 0

    asyncio.run(run())
    assert len(requests) == 2
    assert requests[1].headers["If-None-Match"] == '"saved"'
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))["bundles"]
    assert {source: value["patches"]["version"] for source, value in metadata.items()} == {
        "demo-latest": "v2-dev",
        "demo-stable": "v1",
        "demo-dev": "v2-dev",
    }


@pytest.mark.parametrize("case", ["missing_integration", "unconfigured_integration", "apk_only"])
def test_legacy_discovery_does_not_require_integrations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    monkeypatch.setattr(bundles, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(bundles, "PATCH_BUNDLES_DIR", tmp_path / "internal/cache/bundles")
    monkeypatch.setattr(bundles, "DISCOVERY_STATUS", {"demo-stable": "available"})
    monkeypatch.setattr(bundles, "BUNDLE_METADATA", {})
    folder = bundles.PATCH_BUNDLES_DIR / "demo-patch-bundles"
    folder.mkdir(parents=True)
    old_bundle = folder / "demo-stable-patches-bundle.json"
    old_bundle.write_text('{"patches":{"version":"v0","url":"https://example.test/v0.jar"}}')
    previous = old_bundle.read_bytes()
    patch_release = release("v1")
    extension = "apk" if case == "apk_only" else "jar"
    patch_release["assets"] = [
        {"browser_download_url": f"https://example.test/patches.{extension}"}
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        draft = {**patch_release, "draft": True, "prerelease": True}
        payload = [draft, patch_release] if request.url.path.endswith("/patches/releases") else []
        return httpx.Response(200, json=payload)

    async def run() -> None:
        repo = {"patches": REPO}
        if case != "unconfigured_integration":
            repo["integration"] = "https://api.github.com/repos/example/integrations"
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await bundles.fetch_release_data(client, "demo-stable", repo)
            assert result is (None if case == "apk_only" else True)

    asyncio.run(run())
    if case == "apk_only":
        assert bundles.DISCOVERY_STATUS["demo-stable"] == "no_matching_release"
        assert old_bundle.read_bytes() == previous
    else:
        assert bundles.DISCOVERY_STATUS["demo-stable"] == "available"
        raw = json.loads(old_bundle.read_text())
        assert raw["patches"]["version"] == "v1"
        assert raw["created_at"] == patch_release["published_at"]
        assert raw["is_prerelease"] is False
        assert "integrations" not in raw


@pytest.mark.parametrize(
    "repo",
    [
        "https://github.com/releases-team/releases-tools",
        "https://codeberg.org/releases-team/releases-tools",
    ],
)
def test_release_endpoint_does_not_truncate_repository_names(repo):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json=[release("v1")])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await bundles.get_latest_release(client, repo, False)
            assert result[0] == "v1"

    asyncio.run(run())
    assert len(seen) == 1
    assert "/releases-team/releases-tools/releases?" in seen[0]


def test_download_url_queries_and_uppercase_extensions_are_eligible():
    artifact = "https://example.com/v1/patches.RVP?download=1"
    signature = "https://example.com/v1/patches.RVP.asc?token=signature"
    payload = release("v1")
    payload["assets"] = [{"browser_download_url": url} for url in [artifact, signature]]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[payload]))
        ) as client:
            result = await bundles.get_latest_release(client, REPO, False)
            assert result[0] == "v1"
            assert result[3][".rvp"] == artifact
            assert result[4] == signature

    asyncio.run(run())


def test_signature_matches_the_selected_modern_artifact():
    payload = release("v1")
    urls = [
        "https://example.com/v1/patches.mpp",
        "https://example.com/v1/patches.rvp",
        "https://example.com/v1/patches.mpp.asc",
        "https://example.com/v1/patches.rvp.asc",
    ]
    payload["assets"] = [{"browser_download_url": url} for url in urls]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[payload]))
        ) as client:
            result = await bundles.get_latest_release(client, REPO, False)
            assert result[3][".mpp"] == urls[0]
            assert result[4] == urls[2]

    asyncio.run(run())


def test_gitlab_suffix_prerelease_keeps_stable_and_dev_channels_separate():
    stable = release("v1")
    dev = release("v2-dev")
    del stable["prerelease"]
    del dev["prerelease"]
    dev["name"] = "Development build"
    dev["published_at"] = "2026-10-07T12:00:00Z"

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[dev, stable]))
        ) as client:
            results = await asyncio.gather(
                bundles.get_latest_release(client, "https://gitlab.com/team/patches", False),
                bundles.get_latest_release(client, "https://gitlab.com/team/patches", True),
            )
        assert [result[0] for result in results] == ["v1", "v2-dev"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("older_date", "newer_date"),
    [
        ("2026-10-08T02:00:00+02:00", "2026-10-08T00:30:00Z"),
        ("", "0001-01-01T00:00:00+01:00"),
        ("0001-01-01T00:00:00+01:00", "0001-01-01T00:00:00Z"),
        ("9999-12-31T23:59:59Z", "9999-12-31T23:59:59-01:00"),
    ],
)
def test_release_order_uses_utc_instead_of_offset_wall_clock(older_date, newer_date):
    older = release("v1")
    older["published_at"] = older_date
    newer = release("v2")
    newer["published_at"] = newer_date

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[older, newer]))
        ) as client:
            selected = await bundles.get_latest_release(client, REPO, False, True)
        assert selected[0] == "v2"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("source", "channel"),
    [
        ("team-devtools-stable", "stable"),
        ("team-stabletools-dev", "dev"),
        ("team-latesttools-latest", "latest"),
    ],
)
def test_source_names_with_channel_words_reach_the_catalog(tmp_path, monkeypatch, source, channel):
    from scripts import generate_database as database

    monkeypatch.setattr(bundles, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(bundles, "PATCH_BUNDLES_DIR", tmp_path / "internal/cache/bundles")
    monkeypatch.setattr(bundles, "BUNDLE_METADATA", {})
    monkeypatch.setattr(bundles, "DISCOVERY_STATUS", {})
    settings = {"patches": REPO, "prerelease": channel == "dev", "latest": channel == "latest"}
    config = tmp_path / "config"
    config.mkdir()
    (config / "site.json").write_bytes(
        database.encoded(
            {
                "website": "https://example.test",
                "api": "https://api.example.test",
                "page_size": 2,
            }
        )
    )
    (config / "sources.json").write_bytes(database.encoded({source: settings}))

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=[release("v1", channel == "dev")])
            )
        ) as client:
            assert await bundles.fetch_release_data(client, source, settings)

    asyncio.run(run())
    manifest = database.build_database(tmp_path)
    records = database.read_json(tmp_path / "database" / manifest["snapshot"] / "bundles.json")
    assert len(records) == 1
    assert records[0]["channels"] == [channel]
    assert bundles.BUNDLE_METADATA[source]["base_source"] == source.rsplit("-", 1)[0]


@pytest.mark.parametrize(
    ("status", "headers", "body", "deadline"),
    [
        (403, {"Retry-After": "60"}, "", 160),
        (429, {"Retry-After": "Thu, 01 Jan 1970 00:03:20 GMT"}, "", 200),
        (403, {}, "You have exceeded a secondary rate limit.", 160),
    ],
)
def test_rate_limit_pauses_queued_repositories_but_not_other_hosts(
    monkeypatch, status, headers, body, deadline
):
    clock = [100]
    calls = []
    monkeypatch.setattr(bundles.time, "time", lambda: clock[0])
    monkeypatch.setattr(bundles, "HTTP_SEMAPHORE", asyncio.Semaphore(1))

    async def run():
        first_paused = asyncio.Event()
        queued_paused = asyncio.Event()
        resume = asyncio.Event()

        async def backoff(_attempt, reset_at=None):
            assert reset_at == deadline
            first_paused.set()
            await resume.wait()

        async def cooldown_sleep(delay):
            assert delay == deadline - clock[0] + 1
            queued_paused.set()
            await resume.wait()

        bundles._sleep_with_backoff.side_effect = backoff
        monkeypatch.setattr(bundles.asyncio, "sleep", cooldown_sleep)

        def handler(request):
            calls.append((str(request.url), clock[0]))
            if len(calls) == 1:
                return httpx.Response(status, headers=headers, text=body)
            return httpx.Response(200)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            first = asyncio.create_task(bundles._get_with_retries(client, REPO + "/a", {}))
            await asyncio.wait_for(first_paused.wait(), 1)
            second = asyncio.create_task(bundles._get_with_retries(client, REPO + "/b", {}))
            await asyncio.wait_for(queued_paused.wait(), 1)
            await bundles._get_with_retries(client, "https://gitlab.com/api/v4/projects/demo", {})
            assert len(calls) == 2
            assert calls[-1][0].startswith("https://gitlab.com/")
            clock[0] = deadline + 1
            resume.set()
            await asyncio.wait_for(asyncio.gather(first, second), 1)
        assert all(at > deadline for url, at in calls if url.startswith(REPO + "/b"))

    asyncio.run(run())
    assert len(calls) == 4


@pytest.mark.parametrize("code", [404, 410, 451])
@pytest.mark.parametrize("later_page", [False, True])
def test_release_endpoint_errors_persist_automatic_source_availability(
    tmp_path, monkeypatch, capsys, code, later_page
):
    from scripts.source_policy import PERMANENT_STATUS, source_availability

    monkeypatch.setattr(bundles, "PROJECT_ROOT", tmp_path)
    cache = tmp_path / "internal/cache"
    monkeypatch.setattr(bundles, "PATCH_BUNDLES_DIR", cache / "bundles")
    monkeypatch.setattr(bundles, "METADATA_PATH", cache / "bundle-run-metadata.json")
    monkeypatch.setattr(bundles, "RELEASE_CACHE_FILE", cache / "release_cache.json")
    monkeypatch.setattr(bundles, "_load_sources_sync", lambda: {"demo-stable": {"patches": REPO}})
    def handler(request):
        if later_page and request.url.params.get("page") is None:
            return httpx.Response(200, json=[release("v2")], headers={"X-Next-Page": "2"})
        return httpx.Response(code)

    monkeypatch.setattr(
        bundles, "AsyncClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs),
    )
    assert asyncio.run(bundles.main()) == 0
    issues = json.loads((cache / "refresh-issues.json").read_text())
    assert any(row["error"] == f"HTTP {code}" for row in issues)
    if later_page:
        assert source_availability(tmp_path) == {}
        archive = json.loads((cache / "history/archive.json").read_bytes())
        assert archive["sources"]["https://github.com/example/patches"]["status"] == "incomplete"
        return
    reason = source_availability(tmp_path)["https://github.com/example/patches"]
    assert reason == PERMANENT_STATUS[code]
    output = capsys.readouterr().out
    assert (
        "Historical reconciliation incomplete for https://github.com/example/patches: "
        + PERMANENT_STATUS[code]
    ) in output


def test_successful_pages_checkpoint_independently_before_later_failure(tmp_path, monkeypatch):
    url = f"{REPO}/releases"

    async def get_page(client, target, headers, *, validator_url=None):
        if "page=2" in target:
            raise RuntimeError("Later page failed")
        return httpx.Response(
            200,
            json=[release("v1")],
            headers={"ETag": '"page-one"', "Link": f'<{url}?page=2>; rel="next"'},
            request=httpx.Request("GET", target),
        )

    monkeypatch.setattr(bundles, "_get_with_retries", get_page)

    async def run():
        async with httpx.AsyncClient() as client:
            with pytest.raises(RuntimeError, match="Later page"):
                await bundles._fetch_releases(client, url)

    asyncio.run(run())
    assert not bundles.RELEASE_CACHE_FILE.exists()
    assert len(list((tmp_path / "release-pages").glob("*.json"))) == 1
    saved = bundles._load_release_cache()
    assert saved[url]["releases"] == [release("v1")]
    assert saved[url]["next_url"].endswith("page=2")


def test_disabled_missing_source_keeps_history_without_blocking_discovery(tmp_path, monkeypatch):
    from scripts.release_archive import reconcile_archive

    source = "https://github.com/example/patches"
    inventory = {"demo": {"patches": source, "disabled": False}}
    original = reconcile_archive(tmp_path, inventory, {source: [release("v1")]})
    inventory["demo"]["disabled"] = True
    monkeypatch.setattr(bundles, "PROJECT_ROOT", tmp_path)
    cache = tmp_path / "internal/cache"
    monkeypatch.setattr(bundles, "PATCH_BUNDLES_DIR", cache / "bundles")
    monkeypatch.setattr(bundles, "METADATA_PATH", cache / "bundle-run-metadata.json")
    monkeypatch.setattr(bundles, "_load_sources_sync", lambda: inventory)

    def unexpected_request(request):
        pytest.fail(f"Disabled source was requested: {request.url}")

    monkeypatch.setattr(
        bundles,
        "AsyncClient",
        lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(unexpected_request), **kwargs
        ),
    )
    assert asyncio.run(bundles.main()) == 0
    archive = json.loads((cache / "history/archive.json").read_text(encoding="utf-8"))
    assert archive["sources"][source]["status"] == "disabled"
    assert archive["sources"][source]["required"] is False
    assert archive["releases"] == original["releases"]
