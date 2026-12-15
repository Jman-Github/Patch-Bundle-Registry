import json

import httpx
import pytest

from scripts.source_policy import source_channels
from scripts.update_patch_sources import FEED, discover, update_sources


@pytest.mark.parametrize(
    "target",
    [
        "http://morphe-patches.software/feed",
        "https://user@morphe-patches.software/feed",
        "https://other.test/feed",
        "https://morphe-patches.software:444/feed",
    ],
)
def test_feed_redirect_is_checked_before_the_next_request(tmp_path, target):
    visited = []

    def respond(request):
        visited.append(str(request.url))
        if len(visited) == 1:
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, json={"bundles": [{"source": "github", "repo": "a/b"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError, match="redirect"):
            discover(client, tmp_path)
    assert visited == [FEED]


def test_feed_redirect_tolerates_relative_https_moves(tmp_path):
    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(307, headers={"location": "../new-feed"})
        assert request.url.path == "/new-feed"
        return httpx.Response(200, json={"bundles": [{"source": "github", "repo": "a/b"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert discover(client, tmp_path) == {"github.com/a/b": "https://github.com/a/b"}


def test_updates_sources_and_prunes_only_confirmed_404(tmp_path):
    source_file = tmp_path / "config/sources.json"
    source_file.parent.mkdir()
    inventory = {
        name: {"patches": f"https://github.com/owner/{name}", "disabled": name == "403"}
        for name in (
            "404", "403", "429", "500", "timeout", "moved", "api-only-404", "renamed", "existing",
            "public-timeout", "public-unavailable",
        )
    }
    inventory["existing"]["integrations"] = True
    inventory["existing"]["integration"] = "https://github.com/owner/integrations"
    source_file.write_text(json.dumps(inventory), encoding="utf-8")
    retained = {name: value for name, value in inventory.items() if name != "404"}

    def respond(request):
        if str(request.url) == "https://morphe-patches.software/json/bundles.json":
            return httpx.Response(
                200,
                json={
                    "bundles": [
                        {"source": "github", "repo": "Owner/EXISTING"},
                        {"source": "github", "repo": "owner/404"},
                        {"source": "github", "repo": "another/existing"},
                        {"source": "github", "repo": "Another/EXISTING"},
                        {"source": "gitlab", "repo": "team/subgroup/new"},
                    ]
                },
            )
        if request.url.host == "api.github.com":
            assert request.headers["authorization"] == "Bearer test-token"
            repo = request.url.path.rsplit("/", 1)[1]
            if repo == "timeout":
                raise httpx.ReadTimeout("timeout", request=request)
            codes = {
                "404": 404,
                "403": 403,
                "429": 429,
                "500": 500,
                "moved": 301,
                "api-only-404": 404,
                "renamed": 404,
                "public-timeout": 404,
                "public-unavailable": 404,
            }
            return httpx.Response(codes.get(repo, 200))
        assert "authorization" not in request.headers
        if request.url.path == "/owner/public-timeout":
            raise httpx.ReadTimeout("public check timed out", request=request)
        if request.url.path == "/owner/public-unavailable":
            return httpx.Response(503)
        if request.url.path == "/owner/renamed":
            return httpx.Response(301, headers={"Location": "/owner/new-name"})
        return httpx.Response(404 if request.url.path == "/owner/404" else 200)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        added, removed = update_sources(tmp_path, client, "test-token")
        assert added == ["existing-2", "new"]
        assert removed == ["404"]
        after = source_file.read_bytes()
        assert update_sources(tmp_path, client, "test-token") == ([], [])
        assert source_file.read_bytes() == after

    assert json.loads(after) == {
        **retained,
        "existing-2": {
            "patches": "https://github.com/another/existing",
            "integrations": False,
            "disabled": False,
        },
        "new": {
            "patches": "https://gitlab.com/team/subgroup/new",
            "integrations": False,
            "disabled": False,
        },
    }


@pytest.mark.parametrize(
    "api_retry,public_retry,prune,checks",
    [
        ("7200", "7200", False, 1),
        ("Thu, 01 Jan 2099 00:00:00 GMT", None, False, 1),
        (None, "7200", False, 2),
        (None, "Thu, 01 Jan 2099 00:00:00 GMT", False, 2),
        (None, None, True, 2),
        ("0", "invalid", True, 2),
        ("Thu, 01 Jan 1970 00:00:00 GMT", "0", True, 2),
        pytest.param("9" * 5000, None, True, 2, id="overflow"),
    ],
)
def test_only_definitive_404s_allow_source_pruning(
    tmp_path, api_retry, public_retry, prune, checks
):
    source_file = tmp_path / "config/sources.json"
    source_file.parent.mkdir()
    before = json.dumps({"patches": {"patches": "https://github.com/demo/patches"}}).encode()
    source_file.write_bytes(before)
    calls = []

    def respond(request):
        if str(request.url) == FEED:
            feed = {"bundles": [{"source": "github", "repo": "demo/patches"}]}
            return httpx.Response(200, json=feed)
        calls.append(request.url.host)
        retry = api_retry if request.url.host == "api.github.com" else public_retry
        return httpx.Response(404, headers={"Retry-After": retry} if retry else {})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert update_sources(tmp_path, client) == ([], ["patches"] if prune else [])
    assert calls == ["api.github.com", "github.com"][:checks]
    if not prune:
        assert source_file.read_bytes() == before


def test_updates_sources_from_codeberg_feed_entries(tmp_path):
    source_file = tmp_path / "config/sources.json"
    source_file.parent.mkdir()
    source_file.write_text("{}", encoding="utf-8")

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(
                200, json={"bundles": [{"source": "codeberg", "repo": "Owner/Morphe-Patches"}]}
            )
        assert str(request.url) == "https://codeberg.org/api/v1/repos/Owner/Morphe-Patches"
        assert "authorization" not in request.headers
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert update_sources(tmp_path, client, "test-token") == (["morphe-patches"], [])

    assert json.loads(source_file.read_bytes())["morphe-patches"]["patches"] == (
        "https://codeberg.org/Owner/Morphe-Patches"
    )


def test_aliases_avoid_existing_legacy_channels(tmp_path):
    path = tmp_path / "config/sources.json"
    path.parent.mkdir()
    legacy = {"patches": "https://github.com/legacy/repo", "latest": False}
    path.write_text(json.dumps({"demo-stable": legacy}), encoding="utf-8")

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(
                200,
                json={
                    "bundles": [
                        {"source": "github", "repo": "owner/demo"},
                        {"source": "github", "repo": "owner/other-latest"},
                    ]
                },
            )
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert update_sources(tmp_path, client) == (["demo-2", "other-latest-2"], [])
        assert update_sources(tmp_path, client) == ([], [])
    updated = json.loads(path.read_bytes())
    assert updated["demo-stable"] == legacy
    assert set(source_channels(updated, tmp_path)) == {
        "demo-stable",
        "demo-2-latest",
        "demo-2-stable",
        "demo-2-dev",
        "other-latest-2-latest",
        "other-latest-2-stable",
        "other-latest-2-dev",
    }


@pytest.mark.parametrize(
    "feed",
    [
        httpx.Response(503),
        httpx.Response(200, text="<html>try later</html>"),
        httpx.Response(200, json={"bundles": []}),
        httpx.Response(200, json={"bundles": [{"source": "github", "repo": "../bad"}]}),
        httpx.Response(200, json={"bundles": [{"source": "codeberg", "repo": "owner/repo/extra"}]}),
    ],
)
def test_invalid_feed_leaves_inventory_untouched(tmp_path, feed):
    source_file = tmp_path / "config/sources.json"
    source_file.parent.mkdir()
    before = b'{"old":{"patches":"https://github.com/owner/old"}}\n'
    source_file.write_bytes(before)

    def respond(request):
        assert str(request.url) == FEED
        return feed

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises((ValueError, httpx.HTTPError)):
            update_sources(tmp_path, client)
    assert source_file.read_bytes() == before
