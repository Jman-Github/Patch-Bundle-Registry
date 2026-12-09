import json
import sys
from hashlib import sha256

import httpx
import pytest

from scripts import import_approved_sources as importer
from scripts.import_approved_sources import add_approved_sources, approved_sources

FEED = "https://scraper.example.com/api/approved"
APPROVAL = {
    "forge": "github",
    "repository": "https://github.com/owner/demo",
    "projectId": 42,
    "tag": "v2",
    "extension": ".mpp",
}


def respond_to_release(request):
    if request.url.path == "/repos/owner/demo":
        return httpx.Response(200, json={"id": 42, "private": False})
    assert request.url.path == "/repos/owner/demo/releases/tags/v2"
    return httpx.Response(
        200,
        json={
            "tag_name": "v2",
            "assets": [{
                "name": "demo.mpp",
                "browser_download_url": "https://github.com/owner/demo/releases/download/v2/demo.mpp",
            }],
        },
    )


def inventory(tmp_path):
    path = tmp_path / "config/sources.json"
    path.parent.mkdir()
    path.write_text(
        '{"demo-stable":{"patches":"https://github.com/old/demo","latest":false}}\n',
        encoding="utf-8",
    )
    return path


def test_dry_run_and_repeat_import_preserve_existing_sources(tmp_path):
    path = inventory(tmp_path)
    before = path.read_bytes()
    with httpx.Client(transport=httpx.MockTransport(respond_to_release)) as client:
        assert add_approved_sources(tmp_path, client, [APPROVAL], dry_run=True) == (["demo-2"], [])
        assert path.read_bytes() == before
        assert add_approved_sources(tmp_path, client, [APPROVAL]) == (["demo-2"], [])
        applied = path.read_bytes()
        assert add_approved_sources(tmp_path, client, [APPROVAL]) == ([], [])
        assert applied == path.read_bytes()
    assert json.loads(applied) == {
        **json.loads(before),
        "demo-2": {"patches": APPROVAL["repository"], "integrations": False, "disabled": False},
    }


def test_missing_asset_and_reused_repository_name_cannot_be_imported(tmp_path):
    path = inventory(tmp_path)
    before = path.read_bytes()

    def respond(request):
        if request.url.path == "/repos/owner/demo":
            return httpx.Response(200, json={"id": 42, "private": False})
        return httpx.Response(200, json={"tag_name": "v2", "assets": []})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        added, issues = add_approved_sources(
            tmp_path, client, [APPROVAL, {**APPROVAL, "projectId": 5}]
        )
    assert not added
    assert "no longer lists a qualifying" in issues[0].message
    assert "identity changed" in issues[1].message
    assert not any(issue.deferred for issue in issues)
    assert path.read_bytes() == before


def test_feed_auth_is_sent_to_each_page_and_wrong_version_fails():
    def respond(request):
        assert request.url.host == "scraper.example.com"
        assert request.headers["CF-Access-Client-Id"] == "test-id"
        if request.url.params.get("cursor") is None:
            return httpx.Response(
                200, json={"version": 1, "sources": [APPROVAL], "next": "github:42"}
            )
        return httpx.Response(200, json={"version": 2, "sources": [], "next": None})

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises(ValueError, match="Unexpected approved feed"),
    ):
        approved_sources(client, FEED, {"CF-Access-Client-Id": "test-id"})


def test_workflow_reports_deferred_verification_after_import(tmp_path, monkeypatch):
    path = inventory(tmp_path)
    output = tmp_path / "github-output"
    deferred = {**APPROVAL, "repository": "https://github.com/owner/limited"}

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(
                200, json={"version": 1, "sources": [deferred, APPROVAL], "next": None}
            )
        if request.url.path == "/repos/owner/limited":
            return httpx.Response(404)
        if str(request.url) == deferred["repository"]:
            return httpx.Response(503)
        return respond_to_release(request)

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(importer.httpx, "Client", lambda **_kwargs: client)
    monkeypatch.setattr(importer, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["import_approved_sources"])
    monkeypatch.setenv("APPROVED_SOURCES_URL", FEED)
    monkeypatch.setenv("IMPORT_ACCESS_CLIENT_ID", "fake-id")
    monkeypatch.setenv("IMPORT_ACCESS_CLIENT_SECRET", "fake-secret")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("MISSING_APPROVALS_CACHE", raising=False)
    importer.main()
    assert output.read_text(encoding="utf-8").splitlines() == [
        "verification_deferred=true", "missing_cache_changed=false",
    ]
    assert set(json.loads(path.read_bytes())) == {"demo-stable", "demo-2"}


def test_workflow_backs_off_confirmed_404_and_retries_after_expiry(tmp_path, monkeypatch, capsys):
    path = inventory(tmp_path)
    before = path.read_bytes()
    cache = tmp_path / "missing-approved-sources.json"
    output = tmp_path / "github-output"
    repository_requests = []
    now = 2_000_000_000
    is_missing = True

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(200, json={"version": 1, "sources": [APPROVAL]})
        repository_requests.append(str(request.url))
        if request.url.host == "github.com":
            assert "authorization" not in request.headers
            return httpx.Response(404)
        assert request.headers["authorization"] == "Bearer test-token"
        if is_missing:
            return httpx.Response(404)
        return respond_to_release(request)

    make_client = httpx.Client
    monkeypatch.setattr(
        importer.httpx, "Client", lambda **kwargs: make_client(
            transport=httpx.MockTransport(respond), **kwargs
        ),
    )
    monkeypatch.setattr(importer, "ROOT", tmp_path)
    monkeypatch.setattr(importer, "time", lambda: now)
    monkeypatch.setenv("APPROVED_SOURCES_URL", FEED)
    monkeypatch.setenv("IMPORT_ACCESS_CLIENT_ID", "fake-id")
    monkeypatch.setenv("IMPORT_ACCESS_CLIENT_SECRET", "fake-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("MISSING_APPROVALS_CACHE", str(cache))
    monkeypatch.setattr(sys, "argv", ["import_approved_sources", "--dry-run"])
    importer.main()
    assert not cache.exists()
    assert path.read_bytes() == before
    repository_requests.clear()
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["import_approved_sources"])
    importer.main()
    retry_at = now + importer.MISSING_RETRY_SECONDS
    cache_key = sha256(b"github.com/owner/demo:42").hexdigest()
    assert json.loads(cache.read_bytes()) == {cache_key: retry_at}
    assert repository_requests == [
        "https://api.github.com/repos/owner/demo", APPROVAL["repository"],
    ]
    assert path.read_bytes() == before
    assert "both returned HTTP 404" in capsys.readouterr().out
    assert output.read_text(encoding="utf-8").endswith(
        "verification_deferred=false\nmissing_cache_changed=true\n"
    )

    now = retry_at - 1
    repository_requests.clear()
    importer.main()
    assert not repository_requests
    assert json.loads(cache.read_bytes()) == {cache_key: retry_at}
    assert "24-hour retry delay" in capsys.readouterr().out
    assert output.read_text(encoding="utf-8").endswith("missing_cache_changed=false\n")

    # A read-only preview must explain a skipped approval, not silently report zero additions.
    monkeypatch.setattr(sys, "argv", ["import_approved_sources", "--dry-run"])
    importer.main()
    assert not repository_requests
    assert "cached 404" in capsys.readouterr().out
    assert json.loads(cache.read_bytes()) == {cache_key: retry_at}
    assert path.read_bytes() == before

    monkeypatch.setattr(sys, "argv", ["import_approved_sources"])
    now = retry_at
    is_missing = False
    importer.main()
    assert set(json.loads(path.read_bytes())) == {"demo-stable", "demo-2"}
    assert json.loads(cache.read_bytes()) == {}


@pytest.mark.parametrize(
    ("failure", "deferred"),
    [
        ("api-only-404", False),
        ("redirect", False),
        ("release-404", False),
        ("rate-limit", True),
        ("public-timeout", True),
        ("public-rate-limit", True),
        ("public-unavailable", True),
    ],
)
def test_unconfirmed_repository_absence_is_not_cached(tmp_path, failure, deferred):
    path = inventory(tmp_path)
    before = path.read_bytes()
    cache = {}
    requests = []

    def respond(request):
        requests.append(request.url.path)
        if request.url.host == "github.com":
            assert request.url.path == "/owner/demo"
            if failure == "redirect":
                return httpx.Response(301, headers={"Location": "/owner/new-name"})
            if failure == "public-timeout":
                raise httpx.ReadTimeout("public check timed out", request=request)
            if failure == "public-rate-limit":
                return httpx.Response(429)
            if failure == "public-unavailable":
                return httpx.Response(503)
            assert failure == "api-only-404"
            return httpx.Response(200)
        if failure in {"api-only-404", "redirect"} or failure.startswith("public-"):
            return httpx.Response(404)
        if failure == "rate-limit":
            return httpx.Response(429)
        if request.url.path.endswith("/releases/tags/v2"):
            return httpx.Response(404)
        return respond_to_release(request)

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        for _ in range(2):
            added, issues = add_approved_sources(
                tmp_path, client, [APPROVAL], missing_approvals=cache,
            )
            assert not added
            assert len(issues) == 1
            assert not issues[0].missing
            assert issues[0].deferred is deferred
    assert requests.count("/repos/owner/demo") == 2
    assert cache == {}
    assert path.read_bytes() == before


def test_retry_deadlines_follow_verification_time_within_a_batch(tmp_path, monkeypatch):
    inventory(tmp_path)
    now = 2_000_000_000
    monkeypatch.setattr(importer, "time", lambda: now)
    cache = {sha256(b"github.com/owner/demo:42").hexdigest(): now + 5}
    missing = {**APPROVAL, "repository": "https://github.com/owner/gone", "projectId": 43}

    def respond(request):
        nonlocal now
        if request.url.path.endswith("/gone"):
            now += 3
            return httpx.Response(404)
        return respond_to_release(request)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        added, issues = add_approved_sources(
            tmp_path, client, [missing, APPROVAL], missing_approvals=cache,
        )

    assert added == ["demo-2"]  # Its retry deadline passed while checking the first repository.
    assert len(issues) == 1 and issues[0].missing
    missing_key = sha256(b"github.com/owner/gone:43").hexdigest()
    assert cache == {missing_key: now + importer.MISSING_RETRY_SECONDS}


def test_backoff_does_not_block_a_new_project_at_the_same_path(tmp_path, monkeypatch):
    inventory(tmp_path)
    now = 2_000_000_000
    monkeypatch.setattr(importer, "time", lambda: now)
    cache = {sha256(b"github.com/owner/demo:5").hexdigest(): now + 60}
    with httpx.Client(transport=httpx.MockTransport(respond_to_release)) as client:
        assert add_approved_sources(tmp_path, client, [APPROVAL], missing_approvals=cache) == (
            ["demo-2"], [],
        )
    assert not cache


def test_read_missing_approvals_ignores_oversized_cache(tmp_path):
    cache = tmp_path / "missing-approved-sources.json"
    cache.write_bytes(b" " * (1024 * 1024) + b'{"entry":1}')

    assert importer.read_missing_approvals(cache) == {}


def test_read_missing_approvals_ignores_excessively_nested_json(tmp_path):
    cache = tmp_path / "missing-approved-sources.json"
    nesting = 10_000
    cache.write_text('{"entry":' + "[" * nesting + "0" + "]" * nesting + "}", encoding="utf-8")

    assert importer.read_missing_approvals(cache) == {}


@pytest.mark.parametrize("cache_failure", ["directory", "missing-parent"])
def test_workflow_imports_healthy_approvals_even_when_cache_is_unwritable(
    tmp_path, monkeypatch, capsys, cache_failure,
):
    path = inventory(tmp_path)
    cache = tmp_path / "cache" / "missing-approved-sources.json"
    if cache_failure == "directory":
        cache.mkdir(parents=True)
    output = tmp_path / "github-output"
    missing = {**APPROVAL, "repository": "https://github.com/owner/missing"}

    def respond(request):
        if str(request.url) == FEED:
            return httpx.Response(200, json={"version": 1, "sources": [missing, APPROVAL]})
        if request.url.path.endswith("/missing"):
            return httpx.Response(404)
        return respond_to_release(request)

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(importer.httpx, "Client", lambda **_kwargs: client)
    monkeypatch.setattr(importer, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["import_approved_sources"])
    monkeypatch.setenv("APPROVED_SOURCES_URL", FEED)
    monkeypatch.setenv("IMPORT_ACCESS_CLIENT_ID", "fake-id")
    monkeypatch.setenv("IMPORT_ACCESS_CLIENT_SECRET", "fake-secret")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("MISSING_APPROVALS_CACHE", str(cache))
    importer.main()

    assert set(json.loads(path.read_bytes())) == {"demo-stable", "demo-2"}
    assert output.read_text(encoding="utf-8").splitlines() == [
        "verification_deferred=false", "missing_cache_changed=false",
    ]
    log = capsys.readouterr()
    assert "could not write missing approval cache" in log.err
    assert ("could not read missing approval cache" in log.err) == (cache_failure == "directory")
    assert "both returned HTTP 404" in log.out
    assert "24-hour retry delay" not in log.out
