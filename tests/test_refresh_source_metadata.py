import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
SPEC = importlib.util.spec_from_file_location(
    "repository_metadata",
    Path(__file__).resolve().parents[1] / "scripts/refresh_source_metadata.py",
)
metadata = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(metadata)


def inventory(root, repositories):
    path = root / "config/sources.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        metadata.encoded({str(i): {"patches": url} for i, url in enumerate(repositories)})
    )


def test_github_enrichment_etag_and_daily_throttle(tmp_path, monkeypatch):
    monkeypatch.delenv("GH_PAT", raising=False)
    inventory(tmp_path, ["https://api.github.com/repos/demo/patches"])
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 2:
            assert request.headers["if-none-match"] == "etag"
            return httpx.Response(304)
        return httpx.Response(
            200,
            headers={"etag": "etag"},
            json={
                "owner": {"login": "demo", "avatar_url": "https://example.test/avatar"},
                "name": "patches",
                "stargazers_count": 12,
                "archived": False,
            },
        )

    now = datetime(2026, 10, 7, tzinfo=UTC)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = metadata.refresh(tmp_path, client, now=now)
        assert metadata.refresh(tmp_path, client, now=now + timedelta(hours=1)) == first
        updated = metadata.refresh(tmp_path, client, now=now + timedelta(days=1))
    assert len(calls) == 2
    assert updated["https://github.com/demo/patches"]["source_metadatum"]["repo_stars"] == 12


@pytest.mark.parametrize("avatar", [
    "https://:443/image", "https://img.test:bad/image", "https://img.test:65536/image",
    "https://bad host.test/image", "https://@img.test/image", "https://img.test\\other/image",
])
def test_invalid_repository_avatar_does_not_replace_other_metadata(avatar):
    metadata_row = metadata.metadata_for(
        "https://github.com/demo/patches", {"owner": {"avatar_url": avatar, "login": "owner"}}
    )
    assert metadata_row["owner_avatar_url"] is None
    assert metadata_row["owner_name"] == "owner"


@pytest.mark.parametrize("avatar", ["https://[oops", ["not a URL"], 17, "   ", "https://img.\ntest/a"])
def test_invalid_gitlab_avatar_does_not_discard_repository_metadata(avatar):
    row = metadata.metadata_for(
        "https://gitlab.com/group/project",
        {"namespace": {"avatar_url": avatar, "full_path": "group"}, "star_count": 18},
    )
    assert row["owner_avatar_url"] is None
    assert row["owner_name"] == "group" and row["repo_stars"] == 18


def test_gitlab_subgroup_metadata(tmp_path):
    inventory(tmp_path, ["https://gitlab.com/api/v4/projects/group%2Fteam%2Frepo"])

    def handler(request):
        assert request.url.raw_path.endswith(b"group%2Fteam%2Frepo")
        return httpx.Response(
            200,
            json={
                "namespace": {"full_path": "group/team", "avatar_url": "/avatar.png"},
                "path": "repo",
                "star_count": 4,
                "archived": True,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client)
    row = result["https://gitlab.com/group/team/repo"]["source_metadatum"]
    assert row["is_repo_archived"] and row["owner_avatar_url"] == "https://gitlab.com/avatar.png"


def test_upstream_failure_preserves_cached_metadata_and_other_sources(tmp_path):
    inventory(tmp_path, ["github.com/demo/a", "github.com/demo/b"])
    path = tmp_path / "database/repository-metadata.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        metadata.encoded({"https://github.com/demo/a": {"source_metadatum": {"repo_stars": 5}}})
    )

    def handler(request):
        return httpx.Response(
            404 if request.url.path.endswith("/a") else 200,
            json={"name": "b", "stargazers_count": 8},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client)
    assert result["https://github.com/demo/a"]["source_metadatum"]["repo_stars"] == 5
    assert result["https://github.com/demo/b"]["source_metadatum"]["repo_stars"] == 8


@pytest.mark.parametrize(
    ("status", "retry"),
    [
        (404, "7200"),
        (410, "7200"),
        (451, "7200"),
        (503, "7200"),
        (404, "Wed, 07 Oct 2026 02:00:00 GMT"),
        pytest.param(410, "0" * 5000 + "120", id="padded-delay"),
    ],
)
def test_repository_cooldown_defers_only_that_origin(tmp_path, status, retry):
    first, queued = "https://github.com/demo/a", "https://github.com/demo/b"
    other = "https://gitlab.com/demo/c"
    inventory(tmp_path, [first, queued, other])
    path = tmp_path / "database/repository-metadata.json"
    path.parent.mkdir()
    cached = {url: {"source_metadatum": {"repo_stars": 5}} for url in (first, queued)}
    path.write_bytes(metadata.encoded(cached))
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.path.endswith("/a"):
            return httpx.Response(status, headers={"Retry-After": retry})
        return httpx.Response(200, json={"star_count": 8})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client, now=datetime(2026, 10, 7, tzinfo=UTC))
    assert metadata.read_json(tmp_path / "database/source-availability.json", {}) == {}
    assert calls == ["api.github.com", "gitlab.com"]
    assert result[first]["http_status"] == status
    assert result[first]["source_metadatum"] == cached[first]["source_metadatum"]
    assert result[queued] == cached[queued]
    assert result[other]["source_metadatum"]["repo_stars"] == 8


@pytest.mark.parametrize(
    "retry",
    ["0", "invalid", "Tue, 06 Oct 2026 23:59:59 GMT", pytest.param("9" * 5000, id="overflow")],
)
def test_invalid_or_expired_retry_after_keeps_permanent_status(tmp_path, retry):
    first, queued = "https://github.com/demo/a", "https://github.com/demo/b"
    inventory(tmp_path, [first, queued])

    def handler(request):
        if request.url.path.endswith("/a"):
            return httpx.Response(404, headers={"Retry-After": retry})
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client, now=datetime(2026, 10, 7, tzinfo=UTC))
    assert result[queued]["http_status"] == 200
    availability = metadata.read_json(tmp_path / "database/source-availability.json", {})
    assert availability == {first: "404: Not Found"}


@pytest.mark.parametrize(("status", "headers", "delay"), [
    (429, {"Retry-After": "7200"}, 7200),
    (503, {"Retry-After": "Wed, 07 Oct 2026 02:00:00 GMT"}, 7200),
    (307, {"location": "/renamed", "Retry-After": "120"}, 120),
    (403, {"X-RateLimit-Remaining": "0", "Retry-After": "10"}, 180),
    (429, {}, 60),
    (401, {}, None),
    (404, {"Retry-After": "invalid"}, None),
    (410, {"Retry-After": "Tue, 06 Oct 2026 23:59:59 GMT"}, None),
])
def test_metadata_hands_provider_deadline_to_extraction(tmp_path, status, headers, delay):
    inventory(tmp_path, ["https://gitlab.com/demo/a", "http://gitlab.com/demo/b"])
    now = datetime(2026, 10, 7, tzinfo=UTC)
    timestamp = int(now.timestamp())
    handoff = tmp_path / "internal/provider-cooldowns.json"
    handoff.parent.mkdir()
    expected = {"https://api.github.com:443": timestamp + 240}
    handoff.write_bytes(metadata.encoded(expected))
    calls = []

    def handler(request):
        calls.append(request.url.scheme)
        if request.url.scheme == "http":
            return httpx.Response(200, json={})
        return httpx.Response(
            status, headers={**headers, "X-RateLimit-Reset": str(timestamp + 180)}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        metadata.refresh(tmp_path, client, now=now)
    assert sorted(calls) == ["http", "https"]
    if delay:
        expected["https://gitlab.com:443"] = timestamp + delay
    assert metadata.read_json(handoff) == expected


def test_concurrent_metadata_deadlines_keep_longest_delay(tmp_path):
    from threading import Barrier

    inventory(tmp_path, [f"https://gitlab.com/demo/{name}" for name in "abc"])
    now = datetime(2026, 10, 7, tzinfo=UTC)
    in_flight = Barrier(2, timeout=10)

    def handler(request):
        if request.url.path.endswith("a"):
            return httpx.Response(200, json={})
        in_flight.wait()
        retry = "7200" if request.url.path.endswith("b") else "300"
        return httpx.Response(429, headers={"Retry-After": retry})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        metadata.refresh(tmp_path, client, now=now, workers=2)
    assert metadata.read_json(tmp_path / "internal/provider-cooldowns.json") == {
        "https://gitlab.com:443": int(now.timestamp()) + 7200,
    }


def test_discovery_cooldown_matches_only_the_active_metadata_origin(tmp_path):
    mirror = metadata.REVANCED_OFFICIAL_SOURCE.lower()
    https = "https://gitlab.com/demo/secure"
    http = "http://gitlab.com/demo/plain"
    github = "https://github.com/demo/other"
    inventory(tmp_path, [mirror, https, http, github])
    now = datetime(2026, 10, 7, tzinfo=UTC)
    timestamp = int(now.timestamp())
    handoff = tmp_path / "internal/provider-cooldowns.json"
    handoff.parent.mkdir()
    handoff.write_bytes(metadata.encoded({
        "https://gitlab.com:443": timestamp + 60,
        "https://api.github.com:8443": timestamp + 60,
        "https://api.github.com:443": timestamp,
        "http://gitlab.com:80": "invalid",
    }))
    path = tmp_path / "database/repository-metadata.json"
    path.parent.mkdir()
    cached = {url: {"source_metadatum": {"repo_stars": 5}} for url in (mirror, https)}
    path.write_bytes(metadata.encoded(cached))
    calls = []

    def handler(request):
        calls.append((request.url.scheme, request.url.host))
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client, now=now)
    assert calls == [("http", "gitlab.com"), ("https", "api.github.com")]
    assert result[mirror] == cached[mirror]
    assert result[https] == cached[https]


def test_metadata_cooldown_precedes_redirect_and_leaves_https_independent(tmp_path):
    inventory(tmp_path, [
        "http://gitlab.com/demo/a", "http://gitlab.com/demo/b", "https://gitlab.com/demo/c"
    ])
    calls = []

    def handler(request):
        calls.append(request.url.scheme)
        if len(calls) == 1:
            return httpx.Response(307, headers={"Location": "/renamed", "Retry-After": "120"})
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client)
    assert calls == ["http", "https"]
    assert result["http://gitlab.com/demo/a"]["http_status"] == 307
    assert result["http://gitlab.com/demo/b"] == {}
    assert result["https://gitlab.com/demo/c"]["http_status"] == 200


def test_unauthorized_token_stops_excessive_requests(tmp_path):
    inventory(tmp_path, ["github.com/demo/a", "github.com/demo/b"])
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(401)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        metadata.refresh(tmp_path, client)
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        ({"retry-after": "120", "x-ratelimit-remaining": "4999"}, ""),
        ({"x-ratelimit-remaining": "4999"}, "You have exceeded a secondary rate limit."),
    ],
)
def test_secondary_limit_stops_requests_to_other_repositories(tmp_path, headers, message):
    inventory(tmp_path, ["github.com/demo/a", "github.com/demo/b"])
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(403, headers=headers, text=message)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client)
    assert len(calls) == 1
    assert result["https://github.com/demo/a"]["http_status"] == 403
    assert result["https://github.com/demo/b"] == {}


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_repository_rename_refreshes_recorded_names(tmp_path, monkeypatch, status):
    inventory(tmp_path, ["github.com/old-owner/old-name"])
    monkeypatch.setenv("GH_PAT", "test-token")
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer test-token"
        if len(calls) == 1:
            return httpx.Response(status, headers={"location": "/repositories/123"})
        assert request.url == "https://api.github.com/repositories/123"
        return httpx.Response(
            200, headers={"etag": "renamed"},
            json={"owner": {"login": "new-owner"}, "name": "new-name", "stargazers_count": 9},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client)
    row = result["https://github.com/old-owner/old-name"]
    assert row["source_metadatum"]["owner_name"] == "new-owner"
    assert row["source_metadatum"]["repo_name"] == "new-name"
    assert row["etag"] == "renamed"
    assert len(calls) == 2


@pytest.mark.parametrize(
    "location", ["https://untrusted.example/repo", "http://api.github.com/repositories/123"]
)
def test_metadata_redirect_keeps_credentials_on_the_original_origin(
    tmp_path, monkeypatch, location
):
    inventory(tmp_path, ["github.com/old-owner/old-name"])
    monkeypatch.setenv("GH_PAT", "test-token")
    path = tmp_path / "database/repository-metadata.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(metadata.encoded({
        "https://github.com/old-owner/old-name": {"source_metadatum": {"repo_stars": 7}},
    }))
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(301, headers={"location": location})

    # A caller's client settings must not accidentally forward credentials.
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = metadata.refresh(tmp_path, client)
    assert len(calls) == 1
    assert result["https://github.com/old-owner/old-name"]["source_metadatum"]["repo_stars"] == 7


def test_metadata_redirect_loop_is_bounded_and_other_sources_continue(tmp_path):
    inventory(tmp_path, ["github.com/demo/a", "github.com/demo/b"])
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path.endswith("/a"):
            return httpx.Response(301, headers={"location": "/repos/demo/a"})
        return httpx.Response(200, json={"name": "b"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client)
    assert len(calls) <= 12
    assert result["https://github.com/demo/b"]["source_metadatum"]["repo_name"] == "b"


def morphe_catalog(root, url):
    folder = root / "database/snapshots/test"
    folder.mkdir(parents=True)
    (root / "database/manifest.json").write_bytes(metadata.encoded({"snapshot": "snapshots/test"}))
    (folder / "sources.json").write_bytes(metadata.encoded([{"id": "one", "url": url}]))
    (folder / "bundles.json").write_bytes(metadata.encoded([
        {"source_id": "one", "bundle_type": "Morphe:V1"}
    ]))


@pytest.mark.parametrize("blocked", [True, False])
def test_icon_redirect_respects_and_propagates_cdn_deadlines(tmp_path, blocked):
    url = "https://github.com/demo/patches"
    inventory(tmp_path, [url])
    morphe_catalog(tmp_path, url)
    handoff = tmp_path / "internal/provider-cooldowns.json"
    now = datetime(2026, 10, 7, tzinfo=UTC)
    deadline = {"https://cdn.example.test:443": int(now.timestamp()) + 600}
    if blocked:
        handoff.parent.mkdir(exist_ok=True)
        handoff.write_bytes(metadata.encoded(deadline))
    visited = []

    def handler(request):
        visited.append(request.url.host)
        if request.method == "GET":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(302, headers={"location": "https://cdn.example.test/icon.png"})
        return httpx.Response(429, headers={"Retry-After": "600"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client, now=now)
    assert result[url]["http_status"] == 200
    assert visited == ["api.github.com", "raw.githubusercontent.com"] + (
        [] if blocked else ["cdn.example.test"]
    )
    assert metadata.read_json(handoff) == deadline


def test_morphe_root_icon_is_cached_and_removed_on_404(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_PAT", "private-api-token")
    url = "https://github.com/demo/patches"
    inventory(tmp_path, [url])
    morphe_catalog(tmp_path, url)
    requests = []
    icon_status = 200

    def handler(request):
        requests.append(request)
        if request.method == "HEAD":
            assert request.url == "https://raw.githubusercontent.com/demo/patches/refs/heads/main/patches-bundle.png"
            assert "authorization" not in request.headers
            assert "private-token" not in request.headers
            if icon_status != 200:
                assert request.headers["if-none-match"] == "icon-etag"
            return httpx.Response(
                icon_status, headers={"content-type": "image/png", "etag": "icon-etag"}
            )
        assert request.headers["authorization"] == "Bearer private-api-token"
        if len(requests) > 2:
            assert request.headers["if-none-match"] == "repo-etag"
            return httpx.Response(304)
        return httpx.Response(200, headers={"etag": "repo-etag"}, json={
            "name": "patches", "owner": {"login": "demo", "avatar_url": "https://avatar.test/demo"},
            "default_branch": "main"
        })

    now = datetime(2026, 10, 10, tzinfo=UTC)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client, now=now)
        icon = result[url]["source_metadatum"]["bundle_icon_url"]
        assert icon.endswith("/patches-bundle.png")
        metadata.refresh(tmp_path, client, now=now + timedelta(hours=1))
        assert len(requests) == 2
        icon_status = 304
        result = metadata.refresh(tmp_path, client, now=now + timedelta(days=1))
        assert result[url]["source_metadatum"]["bundle_icon_url"] == icon
        icon_status = 503
        result = metadata.refresh(tmp_path, client, now=now + timedelta(days=2))
        assert result[url]["source_metadatum"]["bundle_icon_url"] == icon
        icon_status = 404
        result = metadata.refresh(tmp_path, client, now=now + timedelta(days=3))
        assert result[url]["source_metadatum"]["bundle_icon_url"] is None


@pytest.mark.parametrize("url, expected", [
    ("https://gitlab.com/team/patches", "https://gitlab.com/team/patches/-/raw/dev%2Fnext/patches-bundle.png"),
    ("https://codeberg.org/team/patches", "https://codeberg.org/team/patches/raw/branch/dev%2Fnext/patches-bundle.png"),
])
def test_other_hosts_use_default_branch_root_icon(tmp_path, url, expected):
    inventory(tmp_path, [url])
    morphe_catalog(tmp_path, url)
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "HEAD":
            assert str(request.url) == expected
            return httpx.Response(200, headers={"content-type": "image/png"})
        return httpx.Response(200, json={
            "owner": {"login": "team"}, "namespace": {"full_path": "team"},
            "name": "patches", "path": "patches", "default_branch": "dev/next"
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client)
    assert len(requests) == 2
    assert result[url]["source_metadatum"]["bundle_icon_url"] == expected


def test_old_etag_cache_backfills_branch_and_ignores_html_icon(tmp_path):
    url = "https://github.com/demo/patches"
    inventory(tmp_path, [url])
    morphe_catalog(tmp_path, url)
    path = tmp_path / "database/repository-metadata.json"
    now = datetime(2026, 10, 10, tzinfo=UTC)
    path.write_bytes(metadata.encoded({url: {
        "etag": "old", "checked_at": now.isoformat(),
        "source_metadatum": {"bundle_icon_url": "https://raw.test/previous.png"}
    }}))

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-type": "text/html"})
        assert "if-none-match" not in request.headers
        return httpx.Response(200, json={"name": "patches", "default_branch": "main"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client, now=now)
    assert not result[url]["source_metadatum"].get("bundle_icon_url")


@pytest.mark.parametrize("discovered", [True, False])
@pytest.mark.parametrize("cooldown", [True, False])
def test_official_discovery_recovers_independently_of_metadata_mirror(
    tmp_path, discovered, cooldown
):
    from scripts.source_policy import write_extraction_policy

    url = metadata.REVANCED_OFFICIAL_SOURCE
    inventory(tmp_path, [url])
    checks = tmp_path / "internal/cache/release-checks.json"
    checks.parent.mkdir(parents=True)
    checks.write_bytes(metadata.encoded({url.lower(): discovered}))
    outages = tmp_path / "database/source-availability.json"
    outages.parent.mkdir()
    outages.write_bytes(metadata.encoded({url.lower(): "404: Not Found"}))
    now = datetime(2026, 10, 7, tzinfo=UTC)
    if cooldown:
        (tmp_path / metadata.PROVIDER_COOLDOWNS_PATH).write_bytes(metadata.encoded({
            "https://gitlab.com:443": int(now.timestamp()) + 60,
        }))

    def handler(request):
        assert not cooldown
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        metadata.refresh(tmp_path, client, now=now)
    assert (url.lower() not in metadata.read_json(outages, {})) is discovered
    assert (not write_extraction_policy(tmp_path)) is discovered


def test_revanced_official_source_routes_to_gitlab_metadata(tmp_path):
    url = "https://github.com/ReVanced/revanced-patches"
    inventory(tmp_path, [url])
    requests = []

    def handler(request):
        requests.append(request)
        assert str(request.url) == "https://gitlab.com/api/v4/projects/ReVanced%2Frevanced-patches"
        return httpx.Response(200, json={
            "namespace": {"full_path": "ReVanced", "avatar_url": None},
            "path": "revanced-patches",
            "description": "Official ReVanced patches",
            "star_count": 136,
            "default_branch": "main",
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = metadata.refresh(tmp_path, client)
    assert len(requests) == 1
    canonical = url.lower()
    assert result[canonical]["http_status"] == 200
    assert result[canonical]["source_metadatum"]["owner_name"] == "ReVanced"
    assert result[canonical]["source_metadatum"]["repo_name"] == "revanced-patches"
    assert result[canonical]["source_metadatum"]["repo_stars"] == 136
