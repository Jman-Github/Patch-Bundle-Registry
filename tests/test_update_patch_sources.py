import json
from itertools import pairwise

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


@pytest.mark.parametrize(
    "api_target,public_target,prune",
    [
        (404, 404, True),
        ("permanent", 404, True),
        ("pending", 404, False),
        ("encoded", 404, False),
        (404, "encoded", False),
        (200, 404, False),
        (404, 200, False),
        (404, 503, False),
        (404, "retry", False),
        (404, "loop", False),
        ("unsafe", 404, False),
    ],
)
def test_github_rename_requires_two_terminal_404s(tmp_path, api_target, public_target, prune):
    path = tmp_path / "config/sources.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"old": {"patches": "https://github.com/team/old"}}))

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(200, json={"bundles": [{"source": "github", "repo": "team/old"}]})
        api = request.url.host == "api.github.com"
        assert request.url.host in {"api.github.com", "github.com"}
        assert request.headers.get("authorization") == ("Bearer test" if api else None)
        target = api_target if api else public_target
        initial = "/repos/team/old" if api else "/team/old"
        location = "/repositories/123" if api else "/team/new"
        assert request.url.raw_path in {initial.encode(), location.encode()}
        if request.url.path == initial or target == "loop":
            if target == "unsafe":
                location = "https://other.test/repositories/123"
            if target == "encoded":
                location = "/repositories%2F123" if api else "/team%2Fnew"
            headers = {"Location": location}
            if target == "pending":
                headers["Retry-After"] = "60"
            return httpx.Response(308 if target == "permanent" else 301, headers=headers)
        assert target not in {"pending", "unsafe", "encoded"}
        if target == "permanent":
            return httpx.Response(404)
        if target == "retry":
            return httpx.Response(404, headers={"Retry-After": "60"})
        return httpx.Response(target)

    assert_pruning_result(tmp_path, path, respond, prune)


@pytest.mark.parametrize(
    "status,location",
    [
        (301, "/login/device"),
        (308, "/settings/profile"),
        (301, "/orgs/team"),
        (301, "/another/renamed"),
        (302, "/team/new"),
        (307, "/team/new"),
    ],
)
def test_ambiguous_github_web_moves_are_not_followed(tmp_path, status, location):
    path = tmp_path / "config/sources.json"
    path.parent.mkdir()
    public = "https://github.com/team/old"
    api = "https://api.github.com/repos/team/old"
    path.write_text(json.dumps({"old": {"patches": public}}))
    calls = []

    def respond(request):
        url = str(request.url)
        if url == FEED:
            return httpx.Response(200, json={"bundles": [{"source": "github", "repo": "team/old"}]})
        calls.append(url)
        if url == public:
            return httpx.Response(status, headers={"Location": location})
        return httpx.Response(404)

    assert_pruning_result(tmp_path, path, respond, False)
    assert calls == [api, public] * 2


@pytest.mark.parametrize(
    "api_moves,web_move,prune",
    [
        ([f"/repos/team/{i}" for i in range(5)], "/team/4", True),
        ([f"/repos/team/{i}" for i in range(6)], "/team/5", False),
        (["/repos/team/new"], "/team/new", True),
        (["/repos/TEAM/New"], "/team/new", True),
        (["/repos/other/new"], None, False),
        (["/repos/team/one"], "/team/two", False),
        (["/repos/team/one", "/repos/team/two"], "/team/two", True),
        (["/repos/team/one", "/repos/team/two"], "/team/one", False),
        (["/repositories/123", "/repos/other/new"], "/team/new", False),
        (["/repositories/123", "/repos/team/new"], "/team/new", True),
        (["/repos/team/one", "/repositories/123"], "/team/two", False),
        (["/repositories/123", "/repositories/456"], "/team/new", False),
        (["/repos/team/new"], None, False),
        ([], "/team/new", False),
    ],
)
def test_github_moves_must_agree(tmp_path, api_moves, web_move, prune):
    path = tmp_path / "config/sources.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"old": {"patches": "https://github.com/team/old"}}))
    chain = ["/repos/team/old", *api_moves]
    moves = dict(pairwise(chain))
    if web_move:
        moves["/team/old"] = web_move

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(200, json={"bundles": [{"source": "github", "repo": "team/old"}]})
        route = request.url.path
        assert route not in {"/repos/other/new", "/repositories/456"}
        if route in moves:
            return httpx.Response(301, headers={"Location": moves[route]})
        assert route in {chain[-1], web_move or "/team/old"}
        return httpx.Response(404)

    assert_pruning_result(tmp_path, path, respond, prune)


@pytest.mark.parametrize("return_path", ["/team/old", "/TEAM/OLD"])
def test_github_cycle_cannot_turn_into_a_confirmed_404(tmp_path, return_path):
    path = tmp_path / "config/sources.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"old": {"patches": "https://github.com/team/old"}}))
    calls = []

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(200, json={"bundles": [{"source": "github", "repo": "team/old"}]})
        route = request.url.path
        if route == "/repos/team/old":
            return httpx.Response(301, headers={"Location": "/repositories/123"})
        if route == "/repositories/123":
            return httpx.Response(404)
        calls.append(route)
        if len(calls) == 1:
            return httpx.Response(301, headers={"Location": "/team/new"})
        if len(calls) == 2:
            return httpx.Response(301, headers={"Location": return_path})
        return httpx.Response(404)

    before = path.read_bytes()
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert update_sources(tmp_path, client, "test") == ([], [])
    assert calls == ["/team/old", "/team/new"]
    assert path.read_bytes() == before


def assert_pruning_result(root, path, respond, prune):
    expected = b"{}\n" if prune else path.read_bytes()
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert update_sources(root, client, "test") == ([], ["old"] if prune else [])
        assert path.read_bytes() == expected
        assert update_sources(root, client, "test") == ([], [])
        assert path.read_bytes() == expected


@pytest.mark.parametrize(
    "location,project_status,release_status,prune",
    [
        ("https://gitlab.com/users/sign_in", 404, 404, True),
        ("https://gitlab.com/users/sign_in", 404, 200, False),
        ("/users/sign_in", 404, 404, True),
        ("/users/sign_in", 404, 200, False),
        ("/users/sign_in", 404, 429, False),
        ("/users/sign_in", 404, 503, False),
        ("/users/sign_in", 404, "retry", False),
        ("/users/sign_in", 404, "sign-in-retry", False),
        ("/users/sign_in", 200, None, False),
        ("/users/sign_in", 403, None, False),
        ("/team/new", 404, None, False),
        ("https://other.test/users/sign_in", 404, None, False),
    ],
)
def test_gitlab_sign_in_requires_missing_project_and_releases(
    tmp_path, location, project_status, release_status, prune
):
    path = tmp_path / "config/sources.json"
    path.parent.mkdir()
    public = "https://gitlab.com/team/old"
    project = "https://gitlab.com/api/v4/projects/team%2Fold"
    releases = project + "/releases?per_page=1"
    path.write_text(json.dumps({"old": {"patches": public}}))
    calls = []

    def respond(request):
        url = str(request.url)
        if url == FEED:
            return httpx.Response(200, json={"bundles": [{"source": "gitlab", "repo": "team/old"}]})
        calls.append(url)
        assert "authorization" not in request.headers
        if url == project:
            return httpx.Response(project_status)
        if url == public:
            headers = {"Location": location}
            if release_status == "sign-in-retry":
                headers["Retry-After"] = "60"
            return httpx.Response(302, headers=headers)
        assert url == releases and release_status not in {None, "sign-in-retry"}
        if release_status == "retry":
            return httpx.Response(404, headers={"Retry-After": "60"})
        return httpx.Response(release_status)

    expected = [project]
    if project_status == 404:
        expected.append(public)
    if release_status not in {None, "sign-in-retry"}:
        expected.append(releases)
    assert_pruning_result(tmp_path, path, respond, prune)
    assert calls == expected * 2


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
