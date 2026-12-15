import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest
from test_generate_database import fixture, snapshot, write

from scripts import discover_releases as discovery
from scripts import generate_database as db
from scripts.git_hosts import auth_headers, endpoint, normalize_source, track_release_repository
from scripts.release_history import save_history


@pytest.fixture(autouse=True)
def isolate_release_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(discovery, "RELEASE_CACHE_FILE", tmp_path / "release_cache.json")


@pytest.mark.parametrize("project", ["team/sub/patches", "team/releases"])
def test_gitlab_release_endpoint_round_trips_to_its_configured_source(project, tmp_path):
    source = "https://gitlab.com/" + project
    api = endpoint(source, root=tmp_path)
    assert normalize_source(api, tmp_path) == source
    assert endpoint(api, root=tmp_path) == api


@pytest.mark.parametrize("route", [
    "/repos/team/releases", "/api/v3/repos/team/releases", "/api/v1/repos/team/releases",
    "/api/v4/projects/team%2Freleases", "/api/v4/projects/team/releases", "/repositories/123",
])
def test_release_path_cursors_keep_the_repository_identity(route):
    endpoint_url = "https://example.test" + route + "/releases"
    identity = track_release_repository({}, endpoint_url)
    expected = {"numeric": "123"} if route == "/repositories/123" else {"named": "team/releases"}
    assert identity == expected
    assert track_release_repository(identity, endpoint_url + "/cursor/older") == identity
    other = endpoint_url.replace("team", "other").replace("123", "456")
    with pytest.raises(ValueError, match="changed repository"):
        track_release_repository(identity, other + "/cursor/older")


def test_decoded_gitlab_subgroup_named_releases_keeps_its_repository(tmp_path):
    project = "team/sub/releases/patches"
    source = "https://gitlab.com/" + project
    decoded = "https://gitlab.com/api/v4/projects/" + project + "/releases"
    assert normalize_source(decoded, tmp_path) == source
    identity = track_release_repository({}, endpoint(source, root=tmp_path))
    assert track_release_repository(identity, decoded + "/cursor/older") == identity
    with pytest.raises(ValueError, match="changed repository"):
        track_release_repository({"named": "team/sub"}, decoded + "?page=2")


def test_git_host_endpoints_and_token_scope(tmp_path, monkeypatch):
    write(
        tmp_path / "config/git-hosts.json",
        {"git.example.test:8443": "gitlab", "gitea.example.test": "gitea"},
    )
    assert normalize_source("codeberg.org/Owner/Repo.git") == "https://codeberg.org/Owner/Repo"
    assert (
        endpoint("https://gitea.com/owner/repo")
        == "https://gitea.com/api/v1/repos/owner/repo/releases"
    )
    assert endpoint("https://git.example.test:8443/team/sub/repo", root=tmp_path) == (
        "https://git.example.test:8443/api/v4/projects/team%2Fsub%2Frepo/releases"
    )
    monkeypatch.setenv("GH_PAT", "public-token")
    monkeypatch.setenv("GIT_HOST_TOKENS", '{"gitea.example.test":"scoped-token"}')
    assert auth_headers("https://gitea.example.test/owner/repo", tmp_path)["Authorization"] == (
        "Bearer scoped-token"
    )
    assert "Authorization" not in auth_headers("codeberg.org/owner/repo", tmp_path)
    assert "Authorization" not in auth_headers("http://gitea.example.test/owner/repo", tmp_path)
    with pytest.raises(ValueError):
        normalize_source("https://unconfigured.example.test/owner/repo", tmp_path)


def test_http_release_headers_never_include_credentials(monkeypatch):
    monkeypatch.setenv("GIT_HOST_TOKENS", '{"github.com":"test", "gitlab.com":"test"}')
    for host, header in (("github.com", "Authorization"), ("gitlab.com", "PRIVATE-TOKEN")):
        assert header not in auth_headers(f"http://{host}/owner/repo")
        assert header in auth_headers(f"https://{host}/owner/repo")


@pytest.mark.parametrize("keep_page_size", [True, False])
def test_all_release_pages_and_cached_pagination(monkeypatch, keep_page_size):
    monkeypatch.setattr(discovery, "RELEASE_CACHE", {})
    seen = []
    first = "https://api.github.com/repos/owner/repo/releases"
    second = first + ("?per_page=100&page=2" if keep_page_size else "?page=2")

    def handler(request):
        seen.append(str(request.url))
        if "if-none-match" in request.headers:
            return httpx.Response(304)
        page = 2 if request.url.params.get("page") == "2" else 1
        headers = {"etag": f'"page{page}"'}
        if page == 1:
            headers["link"] = f'<{second}>; rel="next"'
        return httpx.Response(200, headers=headers, json=[{"tag_name": f"v{page}"}])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert [r["tag_name"] for r in await discovery._fetch_releases(client, first)] == [
                "v1",
                "v2",
            ]
            assert [r["tag_name"] for r in await discovery._fetch_releases(client, first)] == [
                "v1",
                "v2",
            ]

    asyncio.run(run())
    initial = first + "?per_page=100"
    # A headerless 304 needs a fresh Link if the saved URL drops the page size.
    assert seen == [initial, second, initial, *([] if keep_page_size else [initial]), second]


@pytest.mark.parametrize("latest_channel", [False, True])
def test_legacy_prerelease_and_stable_keep_separate_queue_priorities(tmp_path, latest_channel):
    from scripts.release_history import mark_latest_history

    source = "https://github.com/owner/demo"
    fixture(tmp_path, verified=False)
    registry = {}
    inputs = {}
    rows = [("stable", "v1", False, "2026-01-01"), ("preview", "v2", True, "2026-02-01")]
    for key, version, prerelease, created_at in rows:
        relative = f"internal/cache/history/{key}-patch-bundles/{key}-patches-bundle.json"
        raw = {"version": version, "created_at": created_at, "download_url": source + f"/{key}.rvp"}
        inputs[key] = raw
        registry[key] = {"patches": source, "prerelease": prerelease, "cache_path": relative}
    channels = {}
    if latest_channel:
        channels["demo-latest"] = {"patches": source, "latest": True}
        channel = tmp_path / "internal/cache/bundles/demo-patch-bundles"
        preview = inputs["preview"]
        write(channel / "demo-latest-patches-bundle.json", preview)
        write(tmp_path / "config/sources.json", channels)
        # A prior publication knew the file hash but only had the unclassified channel.
        extraction = channel / "demo-latest-extraction.json"
        write(extraction, {**preview, "file_hash": "a" * 64})
        _, previous = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        prior, = previous
        assert not prior["is_prerelease"]
        extraction.unlink()

    for key, raw in inputs.items():
        write(tmp_path / registry[key]["cache_path"], raw)
    mark_latest_history(tmp_path, registry, channels, observations={})
    assert registry["stable"]["is_latest"]
    assert registry["preview"]["is_latest"] == (not latest_channel)

    if latest_channel:
        write(tmp_path / "internal/cache/history/sources.json", registry)
        _, published = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        assert sorted((row["version"], row["is_prerelease"]) for row in published) == [
            ("v1", False), ("v2", True),
        ]
        assert next(row["id"] for row in published if row["version"] == "v2") == prior["id"]


def test_history_is_published_without_replacing_channels_and_restores_on_fresh_runner(tmp_path):
    folder = fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    release_page = "https://github.com/owner/demo/releases/tag/v0"
    releases = [
        {
            "tag_name": "v0",
            "html_url": release_page,
            "published_at": "2025-01-01T00:00:00Z",
            "assets": [{"browser_download_url": "https://example.test/v0.rvp"}],
        },
        {
            "tag_name": "v1",
            "created_at": "2026-01-01T00:00:00Z",
            "assets": [{"browser_download_url": "https://example.test/demo.rvp"}],
        },
    ]
    registry = save_history(tmp_path, inventory, {"https://github.com/owner/demo": releases})
    assert len(registry) == 2
    first = db.build_database(tmp_path)
    snapshot = tmp_path / "database" / first["snapshot"]
    bundles = db.read_json(snapshot / "bundles.json")
    historical = next(b for b in bundles if b["version"] == "v0")
    assert historical["channels"] == []
    assert historical["release_url"] == release_page
    assert historical["need_patches_update"]
    assert next(b for b in bundles if b["version"] == "v1")["is_latest"]
    identifier = historical["legacy_id"]
    assert folder.exists()
    shutil.rmtree(tmp_path / "internal/cache")
    db.restore_catalog_cache(tmp_path)
    second = db.build_database(tmp_path)
    bundles = db.read_json(tmp_path / "database" / second["snapshot"] / "bundles.json")
    restored = next(b for b in bundles if b["version"] == "v0")
    assert restored["legacy_id"] == identifier
    assert restored["release_url"] == release_page
    assert db.read_json(tmp_path / "internal/cache/history/sources.json")


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy", "modern"])
def test_history_reconciliation_uses_version_and_url_from_the_same_artifact(tmp_path, legacy):
    folder = fixture(tmp_path)
    source = "https://github.com/owner/demo"
    url = source + ("/v1.jar" if legacy else "/v1.rvp")
    inventory = {"demo-stable": {"patches": source}}
    write(tmp_path / "config/sources.json", inventory)
    raw = folder / "demo-stable-patches-bundle.json"
    metadata = (
        {"version": "wrapper-tag", "patches": {"version": "v1", "url": url}}
        if legacy else
        {"version": "v1", "download_url": url, "patches": {"version": "old", "url": "old.jar"}}
    )
    write(raw, metadata)
    registry = save_history(tmp_path, inventory, {
        source: [{"tag_name": "v1", "assets": [{"browser_download_url": url}]}],
    })
    assert raw.is_file()
    assert not next(iter(registry.values()))["is_latest"]
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert (bundle["version"], bundle["download_url"]) == ("v1", url)
    assert bundle["channels"] == ["stable"]


def test_history_retries_survive_catalog_roundtrip(tmp_path):
    fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    registry = save_history(
        tmp_path,
        inventory,
        {
            "https://github.com/owner/demo": [
                {
                    "tag_name": "v0",
                    "assets": [{"browser_download_url": "https://example.test/v0.rvp"}],
                }
            ]
        },
    )
    key, settings = next(iter(registry.items()))
    path = tmp_path / settings["cache_path"]
    write(
        path.with_name(f"{key}-extraction.json"),
        {
            "version": "v0",
            "download_url": "https://example.test/v0.rvp",
            "status": "runtime_initialization_failure",
            "attempted_at": "2026-10-08T00:00:00Z",
            "failure_fingerprint": "runtime",
        },
    )
    db.build_database(tmp_path)
    shutil.rmtree(tmp_path / "internal/cache")
    db.restore_catalog_cache(tmp_path)
    registry = db.read_json(tmp_path / "internal/cache/history/sources.json")
    settings = registry[key]
    restored = db.read_json((tmp_path / settings["cache_path"]).with_name(f"{key}-extraction.json"))
    assert restored["attempted_at"] == "2026-10-08T00:00:00Z"
    assert restored["failure_fingerprint"] == "runtime"


def test_all_historical_formats_and_prerelease_are_retained(tmp_path):
    inventory = {"demo-stable": {"patches": "https://codeberg.org/owner/repo"}}
    registry = save_history(
        tmp_path,
        inventory,
        {
            "https://codeberg.org/owner/repo": [
                {
                    "tag_name": f"v0-{ext}",
                    "prerelease": True,
                    "assets": [
                        {
                            "browser_download_url": f"https://codeberg.org/owner/repo/releases/download/v0-{ext}/p.{ext}"
                        }
                    ],
                }
                for ext in ["jar", "mpp", "rvp"]
            ]
        },
    )
    assert len(registry) == 3
    assert all(item["prerelease"] for item in registry.values())
    for item in registry.values():
        raw = json.loads((tmp_path / item["cache_path"]).read_text())
        assert raw["is_prerelease"]


def test_history_merge_preserves_current_legacy_integrations(tmp_path):
    fixture(tmp_path)
    inventory = {"zzz-stable": {"patches": "https://github.com/owner/demo"}}
    write(tmp_path / "config/sources.json", inventory)
    download = "https://example.test/demo.jar"
    integrations = {"version": "v1", "url": "https://example.test/integrations.apk"}
    raw = {"patches": {"version": "v1", "url": download}, "integrations": integrations}
    folder = tmp_path / "internal/cache/bundles/zzz-patch-bundles"
    write(folder / "zzz-stable-patches-bundle.json", raw)
    patches = {"version": "v1", "patches": [{"name": "Patch"}]}
    patch_path = folder / "zzz-stable-patches-list.json"
    write(patch_path, patches)
    proof = {
        "version": "v1",
        "download_url": download,
        "status": "verified",
        "file_hash": "a" * 64,
        "patch_list_hash": db.digest(patch_path.read_bytes()),
    }
    write(folder / "zzz-stable-extraction.json", proof)
    registry = save_history(
        tmp_path,
        inventory,
        {
            "https://github.com/owner/demo": [
                {"tag_name": "v1", "assets": [{"browser_download_url": download}]}
            ]
        },
    )
    key, settings = next(iter(registry.items()))
    historical = tmp_path / settings["cache_path"]
    write(historical.with_name(f"{key}-patches-list.json"), patches)
    write(historical.with_name(f"{key}-extraction.json"), proof)
    manifest = db.build_database(tmp_path)
    bundles = db.read_json(tmp_path / "database" / manifest["snapshot"] / "bundles.json")
    assert len(bundles) == 1
    assert bundles[0]["integrations"] == integrations


@pytest.mark.parametrize("destination", [
    "https://other.test/releases", "https://gitlab.com:8443/releases",
    "http://gitlab.com/releases", "https://user@gitlab.com/releases",
])
def test_release_redirect_rejects_changed_authority(destination):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get("private-token")))
        if request.url.host == "gitlab.com":
            return httpx.Response(302, headers={"location": destination})
        return httpx.Response(200, json=[])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="authority"):
                await discovery._get_with_retries(
                    client,
                    "https://gitlab.com/api/v4/projects/team%2Frepo/releases",
                    {"PRIVATE-TOKEN": "scoped-token"},
                )

    asyncio.run(run())
    assert seen == [("gitlab.com", "scoped-token")]


def test_release_redirect_accepts_an_equivalent_https_authority():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            return httpx.Response(302, headers={"location": "https://GITLAB.COM:443/canonical"})
        return httpx.Response(200, json=[])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await discovery._get_with_retries(client, "https://gitlab.com/releases", {})

    asyncio.run(run())
    assert seen == ["/releases", "/canonical"]


def test_github_discovery_honors_scoped_token(monkeypatch):
    monkeypatch.setenv("GH_PAT", "fallback-token")
    monkeypatch.setenv("GIT_HOST_TOKENS", '{"github.com":"scoped-token"}')
    headers = discovery._headers_for_url("https://api.github.com/repos/owner/repo/releases")
    assert headers["Authorization"] == "Bearer scoped-token"


def test_gitlab_pagination_keeps_page_size(monkeypatch):
    monkeypatch.setattr(discovery, "RELEASE_CACHE", {})
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        page = request.url.params.get("page", "1")
        headers = {"x-next-page": "2"} if page == "1" else {}
        return httpx.Response(200, headers=headers, json=[{"tag_name": "v" + page}])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            releases = await discovery._fetch_releases(
                client, "https://gitlab.com/api/v4/projects/team%2Frepo/releases"
            )
            assert [r["tag_name"] for r in releases] == ["v1", "v2"]

    asyncio.run(run())
    assert seen == [{"per_page": "100"}, {"per_page": "100", "page": "2"}]


@pytest.mark.parametrize(
    ("tag", "prerelease", "expected"),
    [
        ("v1-rc1", None, True),
        ("v1-dev", None, True),
        ("v1-beta", None, True),
        ("v1-dev-build", False, False),
        ("v1", True, True),
    ],
)
def test_historical_prerelease_matches_discovery(tmp_path, tag, prerelease, expected):
    fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    release = {
        "tag_name": tag,
        "assets": [{"browser_download_url": "https://example.test/old.rvp"}],
    }
    if prerelease is not None:
        release["prerelease"] = prerelease
    registry = save_history(tmp_path, inventory, {"https://github.com/owner/demo": [release]})
    assert all(item["prerelease"] is expected for item in registry.values())
    manifest = db.build_database(tmp_path)
    bundles = db.read_json(tmp_path / "database" / manifest["snapshot"] / "bundles.json")
    assert (
        next(b for b in bundles if b["download_url"] == "https://example.test/old.rvp")[
            "is_prerelease"
        ]
        is expected
    )


def test_historical_signature_urls_can_have_independent_queries(tmp_path):
    artifact = "https://example.test/patches.rvp?download=1"
    signature = "https://example.test/patches.rvp.asc?token=signature"
    inventory = {"demo-stable": {"patches": "https://github.com/owner/demo"}}
    registry = save_history(
        tmp_path,
        inventory,
        {
            "https://github.com/owner/demo": [
                {
                    "tag_name": "v0",
                    "assets": [{"browser_download_url": url} for url in [artifact, signature]],
                }
            ]
        },
    )
    settings = next(iter(registry.values()))
    raw = db.read_json(tmp_path / settings["cache_path"])
    assert raw["download_url"] == artifact
    assert raw["signature_download_url"] == signature


def test_history_latest_flags_match_catalog_categories_and_survive_restoration(tmp_path):
    fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    source = "https://github.com/owner/demo"
    releases = [
        {
            "tag_name": "older",
            "created_at": "2025-01-01T00:00:00Z",
            "published_at": "2028-01-01T00:00:00Z",
        },
        {"tag_name": "stable", "created_at": "2027-01-01T02:00:00+02:00"},
        {"tag_name": "dev", "created_at": "2026-02-01T00:00:00.123Z", "prerelease": True},
        {"tag_name": "old-dev", "created_at": "2026-01-01T00:00:00Z", "prerelease": True},
    ]
    for release in releases:
        release["assets"] = [
            {"browser_download_url": f"https://example.test/{release['tag_name']}.rvp"}
        ]
    registry = save_history(tmp_path, inventory, {source: releases})

    def versions(registry):
        return {
            db.read_json(tmp_path / item["cache_path"])["version"]
            for item in registry.values()
            if item.get("is_latest")
        }

    assert versions(registry) == {"stable", "dev"}
    manifest = db.build_database(tmp_path, restore=False)
    _, bundles = snapshot(tmp_path, manifest)
    assert {b["version"] for b in bundles if b["is_latest"]} == versions(registry)
    # A provider outage retains the computed latest work instead of dropping it.
    assert versions(save_history(tmp_path, inventory, {})) == {"stable", "dev"}
    shutil.rmtree(tmp_path / "internal/cache")
    db.restore_catalog_cache(tmp_path)
    assert versions(db.read_json(tmp_path / "internal/cache/history/sources.json")) == {
        "stable",
        "dev",
    }
    # Current channel inputs win equal timestamps and need no extra latest pass.
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for channel in ("latest", "stable"):
        write(
            folder / f"demo-{channel}-patches-bundle.json",
            {
                "version": "stable",
                "created_at": "2027-01-01T00:00:00Z",
                "download_url": "https://example.test/stable.rvp",
                "is_prerelease": False,
            },
        )
    assert versions(save_history(tmp_path, inventory, {source: releases})) == {"dev"}


@pytest.mark.parametrize(
    "replacement",
    [
        {"browser_download_url": "https://example.test/replacement.rvp"},
        {"browser_download_url": "https://example.test/demo.rvp", "digest": "sha256:" + "b" * 64},
        {"browser_download_url": "https://example.test/replacement.mpp"},
    ],
)
def test_latest_history_replacement_is_not_covered_by_a_stale_channel_pointer(
    tmp_path, replacement
):
    fixture(tmp_path)
    registry = save_history(
        tmp_path,
        db.read_json(tmp_path / "config/sources.json"),
        {
            "https://github.com/owner/demo": [
                {
                    "tag_name": "v1",
                    "created_at": "2026-01-01T00:00:00Z",
                    "assets": [replacement],
                }
            ],
        },
    )
    assert next(iter(registry.values()))["is_latest"]
    # A partial cache restore can reintroduce a superseded current-channel file.
    stale = tmp_path / "internal/cache/bundles/demo-patch-bundles/demo-stable-patches-bundle.json"
    write(stale, {"version": "v1", "download_url": "https://example.test/demo.rvp"})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundles[0]["channels"] == []
    assert bundles[0]["import_urls"] == {}
    assert bundles[0]["is_latest"] and bundles[0]["need_patches_update"]
    assert bundles[0]["download_url"] == replacement["browser_download_url"]
    assert bundles[0]["provider_digest"] == replacement.get("digest")


def prerelease_catalog(root):
    folder = fixture(root)
    source = "https://github.com/owner/demo"
    write(root / "config/sources.json", {"demo": {"patches": source, "disabled": False}})
    for path in folder.glob("demo-stable-*"):
        path.unlink()
    for path in folder.glob("demo-latest-*"):
        shutil.copyfile(path, path.with_name(path.name.replace("-latest-", "-dev-")))
    for channel in ("latest", "dev"):
        path = folder / f"demo-{channel}-patches-bundle.json"
        write(path, {**db.read_json(path), "is_prerelease": True})
    release = {
        "tag_name": "v1",
        "prerelease": True,
        "created_at": "2026-01-01T00:00:00Z",
        "assets": [{"browser_download_url": "https://example.test/demo.rvp"}],
    }
    inventory = db.read_json(root / "config/sources.json")
    save_history(root, inventory, {source: [release]})
    manifest = db.build_database(root)
    _, bundles = snapshot(root, manifest)
    assert len(bundles) == 1 and bundles[0]["is_prerelease"]
    return source, inventory, release, bundles[0]["id"]


def test_promoted_prerelease_merges_history_and_preserves_patch_proof(tmp_path):
    source, inventory, release, identifier = prerelease_catalog(tmp_path)
    release["prerelease"] = False
    save_history(tmp_path, inventory, {source: [release]})
    # Stale extraction-run metadata must not reverse the upstream classification.
    write(
        tmp_path / "internal/cache/bundle-run-metadata.json",
        {"bundles": {"demo-latest": {"is_prerelease": True}}},
    )
    manifest = db.build_database(tmp_path)
    path, bundles = snapshot(tmp_path, manifest)
    assert len(bundles) == 1
    bundle = bundles[0]
    assert bundle["id"] == identifier
    assert not bundle["is_prerelease"]
    assert bundle["is_latest"]
    assert "dev" not in bundle["channels"]
    assert bundle["metadata_status"] == "verified" and bundle["patch_count"] == 1
    assert db.read_json(path / f"imports/{bundle['source_id']}.json")[0]["is_prerelease"] is False
    shutil.rmtree(tmp_path / "internal/cache")
    assert db.build_database(tmp_path) == manifest


@pytest.mark.parametrize("change", ["deleted", "draft", "upcoming", "apk_only", "no_assets"])
def test_removed_prerelease_cannot_return_through_history_or_fresh_checkout(tmp_path, change):
    source, inventory, release, identifier = prerelease_catalog(tmp_path)
    if change == "deleted":
        releases = []
    else:
        if change in ("draft", "upcoming"):
            release["draft" if change == "draft" else "upcoming_release"] = True
        else:
            release["assets"] = (
                [{"browser_download_url": "https://example.test/app.apk"}]
                if change == "apk_only"
                else []
            )
        releases = [release]
    assert save_history(tmp_path, inventory, {source: releases}) == {}
    manifest = db.build_database(tmp_path)
    path, bundles = snapshot(tmp_path, manifest)
    assert bundles == []
    assert identifier in db.read_json(path / "availability.json")["retired_history"]
    assert db.read_json(path / "releases.json") == {source: {}}
    shutil.rmtree(tmp_path / "internal/cache")
    restored, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles == []
    assert db.read_json(restored / "releases.json") == {source: {}}
    assert save_history(tmp_path, inventory, {}) == {}


@pytest.mark.parametrize("canonical_exists", [False, True])
@pytest.mark.parametrize("available", [False, True])
def test_inventory_reconciles_legacy_channel_inputs(tmp_path, canonical_exists, available):
    folder = fixture(tmp_path)
    raw = folder / "demo-stable-patches-bundle.json"
    legacy = folder / "demo-stable.json"
    shutil.copyfile(raw, legacy)
    if not canonical_exists:
        raw.unlink()
    proof = folder / "demo-stable-extraction.json"
    before = proof.read_bytes()
    inventory = db.read_json(tmp_path / "config/sources.json")

    release = {
        "tag_name": "v1", "prerelease": False,
        "assets": [{"browser_download_url": "https://example.test/demo.rvp"}],
    }
    releases = [release] if available else []
    save_history(tmp_path, inventory, {"https://github.com/owner/demo": releases})

    assert raw.exists() == (canonical_exists and available)
    assert legacy.exists() == available
    assert proof.read_bytes() == before


def test_retiring_a_legacy_pointer_does_not_promote_its_shadowed_copy(tmp_path):
    folder = fixture(tmp_path)
    canonical = folder / "demo-stable-patches-bundle.json"
    original = db.read_json(canonical)
    shadowed = folder / "demo-stable-patches.json"
    canonical.rename(shadowed)
    selected = folder / "demo-stable.json"
    write(selected, {**original, "version": "removed"})
    source = "https://github.com/owner/demo"
    save_history(tmp_path, db.read_json(tmp_path / "config/sources.json"), {source: [{
        "tag_name": original["version"], "assets": [{"url": original["download_url"]}],
    }]})
    assert not selected.exists()
    assert not shadowed.exists()
    assert (folder / "demo-stable-extraction.json").is_file()


def test_empty_release_list_only_retires_the_successfully_checked_source(tmp_path):
    first = "https://github.com/owner/first"
    second = "https://github.com/owner/second"
    inventory = {"first": {"patches": first}, "second": {"patches": second}}
    release = {
        "tag_name": "v1",
        "prerelease": True,
        "assets": [{"browser_download_url": "https://example.test/demo.rvp"}],
    }
    save_history(tmp_path, inventory, {first: [release], second: [release]})
    registry = save_history(tmp_path, inventory, {first: []})
    assert {item["patches"] for item in registry.values()} == {second}
    assert db.read_json(tmp_path / "internal/cache/history/releases.json") == {
        first: {},
        second: {"v1": True},
    }


def test_upstream_outage_preserves_release_inventory_and_cached_prerelease(tmp_path):
    _source, inventory, _release, identifier = prerelease_catalog(tmp_path)
    observations = tmp_path / "internal/cache/history/releases.json"
    before = observations.read_bytes()
    save_history(tmp_path, inventory, {})
    assert observations.read_bytes() == before
    manifest = db.build_database(tmp_path)
    _, bundles = snapshot(tmp_path, manifest)
    assert len(bundles) == 1 and bundles[0]["id"] == identifier
    assert bundles[0]["is_prerelease"] and bundles[0]["is_latest"]
    assert bundles[0]["metadata_status"] == "verified"
    shutil.rmtree(tmp_path / "internal/cache")
    assert db.build_database(tmp_path) == manifest


def test_historical_extraction_publishes_all_patches_and_restores_verified_list(tmp_path):
    fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    registry = save_history(
        tmp_path,
        inventory,
        {
            "https://github.com/owner/demo": [
                {
                    "tag_name": version,
                    "published_at": stamp,
                    "assets": [{"browser_download_url": url}],
                }
                for version, stamp, url in (
                    ("v0", "2025-01-01T00:00:00Z", "https://example.test/v0.rvp"),
                    ("v1", "2026-01-01T00:00:00Z", "https://example.test/demo.rvp"),
                )
            ]
        },
    )
    key, settings = next(
        (key, row) for key, row in registry.items()
        if db.read_json(tmp_path / row["cache_path"])["version"] == "v0"
    )
    raw = tmp_path / settings["cache_path"]
    patches = [
        {
            "name": name,
            "use": enabled,
            "description": "Historical patch",
            "compatiblePackages": {"com.older": ["1.0"]},
            "options": [{"key": "setting", "default": "old-value"}],
            "dependencies": [],
        }
        for name, enabled in (("Historical patch", True), ("Optional patch", False), (None, True))
    ]
    patch_path = raw.with_name(f"{key}-patches-list.json")
    write(patch_path, {
        "version": "v0", "patches": patches,
        "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
    })
    write(raw.with_name(f"{key}-extraction.json"), {
        "version": "v0", "download_url": "https://example.test/v0.rvp",
        "status": "verified", "file_hash": "a" * 64,
        "runtime": "test:alternate:1", "patch_list_hash": db.digest(patch_path.read_bytes()),
    })
    for restored in (False, True):
        if restored:
            shutil.rmtree(tmp_path / "internal/cache")
            db.restore_catalog_cache(tmp_path)
        manifest = db.build_database(tmp_path)
        output = tmp_path / "database" / manifest["snapshot"]
        bundles = db.read_json(output / "bundles.json")
        older = next(row for row in bundles if row["version"] == "v0")
        assert older["metadata_status"] == "verified"
        assert older["patch_count"] == len(patches)
        assert older["patcher_runtime"] == "test:alternate:1"
        pages = db.read_json(output / "patch-bundle-index.json")[older["id"]]
        published = [
            row for page in pages for row in db.read_json(output / page)
            if row["bundle_id"] == older["id"]
        ]
        assert len(published) == len(patches)
        assert {row.get("name") for row in published} == {row["name"] for row in patches}
        assert any(row["use"] is False for row in published)
        assert all(row["options"][0]["default"] == "old-value" for row in published)
        assert all([(pkg["name"], pkg["versions"]) for pkg in row["packages"]]
                   == [("com.older", ["1.0"])] for row in published)
        assert next(row for row in bundles if row["version"] == "v1")["is_latest"]
