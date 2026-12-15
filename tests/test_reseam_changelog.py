"""Reseam patches.json release descriptions are optional, bounded archive enrichment."""

import asyncio
import hashlib
import json

import httpx
import pytest

from scripts import reseam_changelog as reseam
from scripts.release_archive import reconcile_archive, stable_id
from scripts.release_history import save_history

SOURCE = "https://git.reseam.app/reseam/patches"
ASSET = "https://git.reseam.app/reseam/patches/releases/download/v0.34.0/patches.json"


def release(tag="v0.34.0", *, body="", asset=ASSET, metadata=True):
    assets = [{
        "name": "reseam-patches.reseam",
        "browser_download_url": f"https://git.reseam.app/reseam/patches/releases/download/{tag}/reseam-patches.reseam",
    }]
    if metadata:
        assets.append({"name": "patches.json", "browser_download_url": asset})
    return {
        "id": 123,
        "tag_name": tag,
        "body": body,
        "published_at": "2026-10-14T17:54:23Z",
        "assets": assets,
    }


def document(version="0.34.0", text="- feat: release-specific notes"):
    return {
        "bundle": {"name": "reseam-patches"},
        "releases": [
            {"version": "0.33.0", "description": "Wrong release", "patches": []},
            {"version": version, "description": text, "patches": [{"id": "patch"}]},
        ],
    }


def configure(tmp_path):
    path = tmp_path / "config/git-hosts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"git.reseam.app": "gitea"}))
    return {"reseam": {"patches": SOURCE}}


def run(client, root, releases):
    return asyncio.run(reseam.enrich_reseam_releases(client, root, releases))


def test_metadata_asset_must_be_the_unique_same_host_release_attachment():
    assert reseam.reseam_metadata_asset(SOURCE, release()) == ASSET
    assert reseam.reseam_metadata_asset(SOURCE, release(metadata=False)) is None
    assert reseam.reseam_metadata_asset(
        SOURCE, release(asset="https://evil.example/releases/download/v0.34.0/patches.json")
    ) is None
    assert reseam.reseam_metadata_asset(
        SOURCE, release(asset="http://git.reseam.app/patches.json")
    ) is None
    assert reseam.reseam_metadata_asset(
        SOURCE,
        release(asset="https://git.reseam.app/other/releases/download/v0.34.0/patches.json"),
    ) is None
    duplicate = release()
    duplicate["assets"].append(duplicate["assets"][-1])
    assert reseam.reseam_metadata_asset(SOURCE, duplicate) is None
    duplicate["assets"][-1] = {
        **duplicate["assets"][-1],
        "browser_download_url": ASSET.replace("patches.json", "patches%2Ejson"),
    }
    assert reseam.reseam_metadata_asset(SOURCE, duplicate) is None
    other_bundle = release()
    other_bundle["assets"][0]["name"] = "patch.jar"
    other_bundle["assets"][0]["browser_download_url"] = "https://git.reseam.app/patch.jar"
    assert reseam.reseam_metadata_asset(SOURCE, other_bundle) is None


@pytest.mark.parametrize("asset", [
    ASSET, ASSET.replace("patches.json", "patches%2Ejson"),
    ASSET.replace("git.reseam.app", "GIT.RESEAM.APP:443"),
])
def test_utf8_bom_changelog_is_archived_with_its_release(tmp_path, asset):
    inventory = configure(tmp_path)
    releases = {SOURCE: [release(asset=asset)]}
    notes = "Correction publi\u00e9e"
    payload = json.dumps(document(text=notes), ensure_ascii=False).encode("utf-8-sig")

    async def enrich():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
        async with httpx.AsyncClient(transport=transport) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, releases)

    asyncio.run(enrich())
    archive = reconcile_archive(tmp_path, inventory, releases)
    saved, = archive["releases"].values()
    assert saved["reseam_metadata_checked"]
    assert saved["changelog"] == notes


def test_changelog_matching_rejects_other_versions_bad_format_and_oversized_notes():
    assert reseam.reseam_release_notes(document(), "v0.34.0") == "- feat: release-specific notes"
    assert reseam.reseam_release_notes(document(), "v0.32.0") is None
    assert reseam.reseam_release_notes(document("0.34.0", ""), "v0.34.0") is None
    assert reseam.reseam_release_notes({"patches": []}, "v0.34.0") is None
    assert reseam.reseam_release_notes(
        document(text="x" * (reseam.MAX_RESEAM_NOTES_BYTES + 1)), "v0.34.0"
    ) is None
    repeated = document()
    repeated["releases"].append(repeated["releases"][-1])
    assert reseam.reseam_release_notes(repeated, "v0.34.0") is None


@pytest.mark.parametrize("starts_with_id", [True, False])
def test_archive_reuses_unchanged_asset_and_prefers_native_notes(
    tmp_path, monkeypatch, starts_with_id
):
    inventory = configure(tmp_path)
    monkeypatch.setenv("GIT_HOST_TOKENS", '{"git.reseam.app":"secret"}')
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer secret"
        assert str(request.url) == ASSET
        return httpx.Response(200, json=document())

    async def enrich(releases):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, releases)

    first = {SOURCE: [release()]}
    if not starts_with_id:
        del first[SOURCE][0]["id"]
    asyncio.run(enrich(first))
    archived = reconcile_archive(tmp_path, inventory, first)
    identity = stable_id(SOURCE, "123" if starts_with_id else first[SOURCE][0]["tag_name"])
    assert archived["releases"][identity]["changelog"] == "- feat: release-specific notes"
    assert archived["releases"][identity]["release_notes"] == "- feat: release-specific notes"
    assert archived["releases"][identity]["reseam_metadata_url"] == ASSET
    assert len(requests) == 1

    # A fresh discovery process reuses the committed archive without downloading.
    second = {SOURCE: [release()]}
    if starts_with_id:
        del second[SOURCE][0]["id"]
    asyncio.run(enrich(second))
    again = reconcile_archive(tmp_path, inventory, second)
    assert len(requests) == 1
    assert set(again["releases"]) == {identity}
    assert again["releases"][identity]["changelog"] == "- feat: release-specific notes"

    upstream = {SOURCE: [release(body="Publisher's release notes")]}
    asyncio.run(enrich(upstream))
    preferred = reconcile_archive(tmp_path, inventory, upstream)
    assert preferred["releases"][identity]["changelog"] == "- feat: release-specific notes"
    assert len(requests) == 1
    assert preferred["releases"][identity]["reseam_metadata_description"] == (
        "- feat: release-specific notes"
    )


@pytest.mark.parametrize("budget", [0, 1])
@pytest.mark.parametrize("initial_status", [200, 503])
def test_renamed_tag_selects_its_own_notes_from_the_same_attachment(
    tmp_path, monkeypatch, budget, initial_status
):
    inventory = configure(tmp_path)
    calls = []

    payload = document()
    payload["releases"][0]["description"] = "Notes for 0.33.0"

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(initial_status if len(calls) == 1 else 200, json=payload)

    async def refresh(row):
        releases = {SOURCE: [row]}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, releases)
        return reconcile_archive(tmp_path, inventory, releases)["releases"]

    original = release()
    old_id, = asyncio.run(refresh(original))
    renamed = {**original, "tag_name": "v0.33.0", "body": "Updated publisher notes"}
    monkeypatch.setattr(reseam, "MAX_RESEAM_DOWNLOADS_PER_RUN", budget)
    records = asyncio.run(refresh(renamed))
    assert set(records) == {old_id}
    assert records[old_id]["changelog"] == ("Notes for 0.33.0" if budget else renamed["body"])
    assert calls == [ASSET] * (1 + budget)
    assert not records[old_id].get("reseam_metadata_attempted_at")


def test_archive_and_bundle_history_ignore_notes_attached_to_a_previous_tag(tmp_path):
    inventory = configure(tmp_path)
    row = release(body="Publisher notes")
    row["_reseam_notes"] = {
        "tag": row["tag_name"], "url": ASSET, "revision": reseam.reseam_asset_revision(row, ASSET),
        "description": "Original tag notes", "verified": True,
    }
    row["tag_name"] = "v0.33.0"
    releases = {SOURCE: [row]}
    saved, = reconcile_archive(tmp_path, inventory, releases)["releases"].values()
    assert saved["changelog"] == "Publisher notes"
    item, = save_history(tmp_path, inventory, releases).values()
    metadata = json.loads((tmp_path / item["cache_path"]).read_bytes())
    assert metadata["description"] == "Publisher notes"


def test_replaced_asset_same_url_refreshes_changelog(tmp_path):
    inventory = configure(tmp_path)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json=document(text=f"Updated #{len(calls)}"))

    async def enrich(releases):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, releases)

    old = release()
    old["assets"][-1]["uuid"] = "original"
    first = {SOURCE: [old]}
    asyncio.run(enrich(first))
    reconcile_archive(tmp_path, inventory, first)

    replacement = release()
    replacement["assets"][-1]["uuid"] = "replacement"
    second = {SOURCE: [replacement]}
    asyncio.run(enrich(second))
    result = reconcile_archive(tmp_path, inventory, second)
    assert len(calls) == 2
    assert result["releases"][stable_id(SOURCE, "123")]["changelog"] == "Updated #2"


@pytest.mark.parametrize("incomplete_status", [200, 202, 206])
def test_invalid_success_response_is_retried_after_upstream_recovers(tmp_path, incomplete_status):
    inventory = configure(tmp_path)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            # Some proxies return a 200 HTML/error page during an outage.
            if incomplete_status == 200:
                return httpx.Response(200, content=b"<html>Upstream unavailable</html>")
            return httpx.Response(incomplete_status, json=document(text="Provisional notes"))
        return httpx.Response(200, json=document(text="Recovered notes"))

    async def enrich(records):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, records)

    first = {SOURCE: [release(body="Publisher notes")]}
    asyncio.run(enrich(first))
    archived = reconcile_archive(tmp_path, inventory, first)
    identity = stable_id(SOURCE, "123")
    assert archived["releases"][identity]["changelog"] == "Publisher notes"
    assert not archived["releases"][identity].get("reseam_metadata_checked")
    assert archived["releases"][identity]["reseam_metadata_attempted_at"]

    # An unchanged failed response is retried after its cooldown expires.
    archive_file = tmp_path / "internal/cache/history/archive.json"
    archived["releases"][identity]["reseam_metadata_attempted_at"] = (
        "2020-01-01T00:00:00+00:00"
    )
    archive_file.write_text(json.dumps(archived), encoding="utf-8")
    second = {SOURCE: [release(body="Publisher notes")]}
    asyncio.run(enrich(second))
    archived = reconcile_archive(tmp_path, inventory, second)
    assert calls == [ASSET, ASSET]
    assert archived["releases"][identity]["changelog"] == "Recovered notes"
    assert archived["releases"][identity]["reseam_metadata_checked"] is True


def test_expired_retries_leave_room_for_unchecked_changelogs(tmp_path, monkeypatch):
    inventory = configure(tmp_path)
    tags = ["v3", "v2", "v1"]
    rows = []
    for index, tag in enumerate(tags):
        row = release(tag, asset=ASSET.replace("v0.34.0", tag))
        row.update(id=index, published_at=f"2026-10-0{3 - index}T00:00:00Z")
        rows.append(row)
    releases = {SOURCE: rows}
    calls = []

    def handler(request):
        tag = request.url.path.split("/")[-2]
        calls.append(tag)
        if tag == "v1":
            return httpx.Response(200, json=document("1", "Historical notes"))
        return httpx.Response(503)

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, releases, prioritized={
                (SOURCE, "v3"),
            })
        return reconcile_archive(tmp_path, inventory, releases)

    monkeypatch.setattr(reseam, "MAX_RESEAM_DOWNLOADS_PER_RUN", 2)
    archive = asyncio.run(refresh())
    assert calls == ["v3", "v2"]
    # Simulate a later refresh with two expired failures. v2 was tried least recently.
    for record in archive["releases"].values():
        if record["tag"] in ("v3", "v2"):
            day = "02" if record["tag"] == "v3" else "01"
            record["reseam_metadata_attempted_at"] = f"2020-01-{day}T00:00:00Z"
    (tmp_path / "internal/cache/history/archive.json").write_text(json.dumps(archive))
    archive = asyncio.run(refresh())
    assert calls[2:] == ["v1", "v2"]
    assert archive["releases"][stable_id(SOURCE, "2")]["changelog"] == "Historical notes"


def test_failed_metadata_does_not_starve_historical_release_backfill(tmp_path):
    inventory = configure(tmp_path)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=b"Invalid JSON")

    releases = []
    for index in range(reseam.MAX_RESEAM_DOWNLOADS_PER_RUN + 2):
        tag = f"v0.{index}.0"
        item = release(tag, asset=ASSET.replace("v0.34.0", tag))
        item["id"] = index
        item["published_at"] = f"2026-10-{index + 1:02d}T00:00:00Z"
        releases.append(item)

    async def enrich(records):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, records)

    first = {SOURCE: releases}
    asyncio.run(enrich(first))
    first_archive = reconcile_archive(tmp_path, inventory, first)
    assert len(calls) == reseam.MAX_RESEAM_DOWNLOADS_PER_RUN

    second = {SOURCE: [dict(item) for item in releases]}
    for item in second[SOURCE]:
        del item["id"]
    asyncio.run(enrich(second))
    second_archive = reconcile_archive(tmp_path, inventory, second)
    assert len(calls) == len(releases)
    assert len(set(calls)) == len(releases)
    # A cached release page may carry old enrichment. Its retry time must not
    # slide forward each refresh, or the failed version is never retried.
    first_identity = stable_id(SOURCE, str(releases[-1]["id"]))
    assert second_archive["releases"][first_identity]["reseam_metadata_attempted_at"] == (
        first_archive["releases"][first_identity]["reseam_metadata_attempted_at"]
    )


@pytest.mark.parametrize("status", [200, 503])
def test_shared_changelog_uses_one_budget_slot_for_all_matching_releases(
    tmp_path, monkeypatch, status,
):
    inventory = configure(tmp_path)
    mirror = "https://git.reseam.app/mirror/patches"
    inventory["mirror"] = {"patches": mirror}
    shared = release(body="Publisher notes")
    mirrored = release(body="Mirror notes")
    mirrored["assets"][1]["id"] = 456
    newer = release("v1.0", asset=ASSET.replace("v0.34.0", "v1.0"))
    newer.update(id=789, published_at="2026-10-20T00:00:00Z")
    records = {SOURCE: [shared, newer], mirror: [mirrored]}
    monkeypatch.setattr(reseam, "MAX_RESEAM_DOWNLOADS_PER_RUN", 1)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(status, json=document(text="Shared release notes"))

    async def enrich():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(
                client, tmp_path, records, prioritized={(mirror, mirrored["tag_name"])},
            )

    asyncio.run(enrich())
    assert calls == [ASSET]
    assert "_reseam_notes" not in newer
    archived = reconcile_archive(tmp_path, inventory, records)
    for source, row in ((SOURCE, shared), (mirror, mirrored)):
        saved = archived["releases"][stable_id(source, "123")]
        assert saved["reseam_metadata_revision"] == reseam.reseam_asset_revision(row, ASSET)
        assert saved["reseam_metadata_checked"] is (status == 200)
        assert saved["changelog"] == ("Shared release notes" if status == 200 else row["body"])
        assert bool(saved.get("reseam_metadata_attempted_at")) is (status != 200)


def test_shared_changelog_checks_each_releases_digest_before_caching_notes(tmp_path):
    inventory = configure(tmp_path)
    mirror = "https://git.reseam.app/mirror/patches"
    inventory["mirror"] = {"patches": mirror}
    body = json.dumps(document(text="Native notes")).encode("utf-8-sig")
    original = release(body="Original publisher notes")
    original["assets"][1]["digest"] = "sha256:" + hashlib.sha256(body).hexdigest().upper()
    mirrored = release(body="Mirror publisher notes")
    mirrored["assets"][1]["digest"] = "b" * 64
    mirrored["assets"].append({"name": "Release metadata", "browser_download_url": ASSET})
    releases = {SOURCE: [original], mirror: [mirrored]}
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=body)

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, releases)
        return reconcile_archive(tmp_path, inventory, releases)["releases"]

    archived = asyncio.run(refresh())
    assert calls == [ASSET]
    good, mismatch = (archived[stable_id(source, "123")] for source in (SOURCE, mirror))
    assert good["changelog"] == "Native notes"
    assert good["reseam_metadata_checked"]
    assert mismatch["changelog"] == "Mirror publisher notes"
    assert not mismatch["reseam_metadata_checked"]
    assert mismatch["reseam_metadata_attempted_at"]
    pointers = save_history(tmp_path, inventory, releases)
    descriptions = {
        row["patches"]: json.loads((tmp_path / row["cache_path"]).read_bytes())["description"]
        for row in pointers.values()
    }
    assert descriptions == {SOURCE: "Native notes", mirror: "Mirror publisher notes"}

    asyncio.run(refresh())
    assert calls == [ASSET]
    mirrored["assets"][1]["digest"] = original["assets"][1]["digest"]
    repaired = asyncio.run(refresh())[stable_id(mirror, "123")]
    assert calls == [ASSET, ASSET]
    assert repaired["changelog"] == "Native notes"
    assert repaired["reseam_metadata_checked"]


def test_previously_cached_notes_with_a_checksum_are_checked_again(tmp_path):
    inventory = configure(tmp_path)
    item = release(body="Publisher notes")
    digest = "sha256:" + "a" * 64
    item["assets"][1]["digest"] = digest
    releases = {SOURCE: [item]}
    archive = reconcile_archive(tmp_path, inventory, releases)
    saved, = archive["releases"].values()
    # The earlier cache revision recorded the provider's metadata without checking the download.
    old_key = json.dumps([ASSET, [[None, None, digest, None, None, None]]], separators=(",", ":"))
    saved.update(
        reseam_metadata_revision=hashlib.sha256(old_key.encode()).hexdigest(),
        reseam_metadata_checked=True, reseam_metadata_url=ASSET,
        reseam_metadata_description="Previously cached notes",
    )
    (tmp_path / "internal/cache/history/archive.json").write_text(json.dumps(archive))

    async def refresh():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=document()))
        async with httpx.AsyncClient(transport=transport) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, releases)

    asyncio.run(refresh())
    saved, = reconcile_archive(tmp_path, inventory, releases)["releases"].values()
    assert saved["changelog"] == "Publisher notes"
    assert not saved["reseam_metadata_checked"]
    assert saved["reseam_metadata_attempted_at"]


def test_one_attachment_can_supply_distinct_changelogs_with_one_download(tmp_path, monkeypatch):
    inventory = configure(tmp_path)
    current = release(body="Publisher notes")
    older = {**current, "id": 122, "tag_name": "v0.33.0"}
    missing = {**current, "id": 121, "tag_name": "v0.32.0"}
    releases = {SOURCE: [current, older, missing]}
    payload = document(text="Current notes")
    payload["releases"][0]["description"] = "Older notes"
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json=payload)

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, releases)
        return reconcile_archive(tmp_path, inventory, releases)

    monkeypatch.setattr(reseam, "MAX_RESEAM_DOWNLOADS_PER_RUN", 1)
    archive = asyncio.run(refresh())
    assert calls == [ASSET]
    by_tag = {row["tag"]: row for row in archive["releases"].values()}
    assert by_tag["v0.34.0"]["changelog"] == "Current notes"
    assert by_tag["v0.33.0"]["changelog"] == "Older notes"
    assert by_tag["v0.32.0"]["changelog"] == "Publisher notes"
    assert by_tag["v0.32.0"]["reseam_metadata_attempted_at"]


@pytest.mark.parametrize("first_status", [200, 503])
@pytest.mark.parametrize("second_status", [200, 503])
def test_new_tag_refreshes_shared_notes_without_resetting_other_tags_on_failure(
    tmp_path, first_status, second_status
):
    inventory = configure(tmp_path)
    original = release(body="Publisher notes")
    shared = {SOURCE: [original]}
    calls = []

    async def refresh(status, text):
        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(status, json=document(text=text))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, shared)
        records = reconcile_archive(tmp_path, inventory, shared)["releases"]
        return records[stable_id(SOURCE, "123")]

    before = asyncio.run(refresh(first_status, "Original notes"))
    shared[SOURCE].append({**original, "tag_name": "v0.33.0", "id": 122})
    after = asyncio.run(refresh(second_status, "Corrected notes"))
    assert calls == [ASSET, ASSET]
    if second_status == 200:
        assert after["changelog"] == "Corrected notes"
        assert after["reseam_metadata_checked"]
    else:
        assert after["changelog"] == before["changelog"]
        attempted_at = "reseam_metadata_attempted_at"
        assert after.get(attempted_at) == before.get(attempted_at)


def test_selected_stable_release_is_fetched_before_newer_unselected_history(tmp_path):
    configure(tmp_path)
    calls = []

    def handler(request):
        tag = str(request.url).split("/")[-2]
        calls.append(tag)
        return httpx.Response(200, json=document(tag.removeprefix("v"), "Notes " + tag))

    releases = []
    for index in range(30):
        tag = f"v0.{index}.0"
        item = release(tag, asset=ASSET.replace("v0.34.0", tag))
        item["id"] = index
        item["published_at"] = f"2026-10-{index + 1:02d}T00:00:00Z"
        releases.append(item)
    # The penultimate release was published after midnight UTC on October 30.
    releases[-2]["published_at"] = "2026-10-29T23:45:00-04:00"
    records = {SOURCE: releases}

    async def enrich():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(
                client, tmp_path, records, prioritized={(SOURCE, "v0.1.0")}
            )

    asyncio.run(enrich())
    assert len(calls) == reseam.MAX_RESEAM_DOWNLOADS_PER_RUN
    assert calls[:3] == ["v0.1.0", "v0.28.0", "v0.29.0"]
    assert releases[1]["_reseam_notes"]["description"] == "Notes v0.1.0"


@pytest.mark.parametrize("failure", ["invalid_url", "decoder_depth"])
def test_unreadable_attachment_does_not_interrupt_other_releases(tmp_path, monkeypatch, failure):
    inventory = configure(tmp_path)
    other = release("v1", asset=ASSET.replace("v0.34.0", "v1"))
    other["id"] = 456
    url = ASSET + "?label=one\ntwo" if failure == "invalid_url" else ASSET
    bad = release(body="Publisher notes", asset=url)
    decode = json.loads

    def load_json(data, *args, **kwargs):
        if data == "nested attachment":
            raise RecursionError("JSON nesting exceeds the decoder limit")
        return decode(data, *args, **kwargs)

    monkeypatch.setattr(json, "loads", load_json)
    records = {SOURCE: [bad, other]}

    def handler(request):
        if str(request.url) == ASSET:
            return httpx.Response(200, text="nested attachment")
        assert str(request.url) == other["assets"][1]["browser_download_url"]
        return httpx.Response(200, json=document("1", "Other release notes"))

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, records)

    asyncio.run(refresh())
    archived = reconcile_archive(tmp_path, inventory, records)["releases"]
    failed = archived[stable_id(SOURCE, "123")]
    assert failed["changelog"] == "Publisher notes"
    assert failed["reseam_metadata_attempted_at"]
    assert archived[stable_id(SOURCE, "456")]["changelog"] == "Other release notes"


def test_bad_redirect_and_oversized_payload_do_not_publish_untrusted_notes(tmp_path):
    configure(tmp_path)

    async def check(handler):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await reseam.fetch_reseam_release_notes(
                client, SOURCE, ASSET, "v0.34.0", tmp_path
            )

    assert asyncio.run(check(
        lambda _: httpx.Response(302, headers={"Location": "https://evil.example/patches.json"})
    )) is None
    assert asyncio.run(check(
        lambda _: httpx.Response(200, headers={"Content-Length": "99999999"}, content=b"{}")
    )) is None
    assert asyncio.run(check(
        lambda _: httpx.Response(200, content=b"x" * (reseam.MAX_RESEAM_JSON_BYTES + 1))
    )) is None


def test_historical_downloads_are_bounded_and_changelogs_do_not_leak_versions(tmp_path):
    configure(tmp_path)
    calls = []

    def handler(request):
        calls.append(request)
        tag = str(request.url).split("/")[-2]
        return httpx.Response(200, json=document(tag.removeprefix("v"), "Notes " + tag))

    releases = []
    for index in range(30):
        tag = f"v0.{index}.0"
        item = release(tag, asset=ASSET.replace("v0.34.0", tag))
        item["id"] = index
        item["published_at"] = f"2026-10-{index % 28 + 1:02d}T00:00:00Z"
        releases.append(item)
    records = {SOURCE: releases}

    async def enrich():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, records)

    asyncio.run(enrich())
    assert len(calls) == reseam.MAX_RESEAM_DOWNLOADS_PER_RUN
    assert sum("_reseam_notes" in item for item in releases) == reseam.MAX_RESEAM_DOWNLOADS_PER_RUN
    saved = reconcile_archive(tmp_path, {"reseam": {"patches": SOURCE}}, records)
    for item in releases:
        archive = saved["releases"][stable_id(SOURCE, str(item["id"]))]
        expected = item.get("_reseam_notes", {}).get("description")
        assert archive["changelog"] == (expected or "")


def mock_discovery(tmp_path, monkeypatch, inventory, handler):
    from scripts import discover_releases as discovery

    configure(tmp_path)
    (tmp_path / "config/sources.json").write_text(json.dumps(inventory))
    monkeypatch.setattr(discovery, "PROJECT_ROOT", tmp_path)
    cache = tmp_path / "internal/cache"
    monkeypatch.setattr(discovery, "PATCH_BUNDLES_DIR", cache / "bundles")
    monkeypatch.setattr(discovery, "METADATA_PATH", cache / "bundle-run-metadata.json")
    monkeypatch.setattr(discovery, "RELEASE_CACHE_FILE", cache / "release_cache.json")
    monkeypatch.setattr(discovery, "RELEASE_CACHE", {})
    monkeypatch.setattr(discovery, "RELEASE_REQUESTS", {})
    monkeypatch.setattr(discovery, "RELEASE_COOLDOWNS", {})
    monkeypatch.setattr(discovery, "HTTP_SEMAPHORE", asyncio.Semaphore(6))
    monkeypatch.setattr(discovery, "_load_sources_sync", lambda: inventory)
    monkeypatch.setattr(discovery, "RELEASE_CACHE_LOCK", asyncio.Lock())
    monkeypatch.setattr(
        discovery,
        "AsyncClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs),
    )
    return discovery


def hosted_release(repository, tag="v0.34.0", release_id=123):
    row = release(tag, asset=ASSET.replace("v0.34.0", tag))
    row["id"] = release_id
    for asset in row["assets"]:
        asset["browser_download_url"] = asset["browser_download_url"].replace(SOURCE, repository)
    return row


def test_discovery_defers_uncached_notes_but_keeps_cached_notes_and_other_origins(
    tmp_path, monkeypatch
):
    community = "https://git.reseam.app/community/patches"
    github = "https://github.com/community/patches"
    inventory = {
        "community": {"patches": community},
        "limited": {"patches": "https://git.reseam.app/community/limited"},
        "github": {"patches": github},
        "api-limit": {"patches": "https://github.com/community/limited"},
    }
    cached = hosted_release(community)
    new = hosted_release(community, "v0.35.0-dev", 124)
    new.update(prerelease=True, body="Publisher notes", published_at="2026-10-15T12:00:00Z")
    downloads = []

    def handler(request):
        if request.url.path.endswith("/limited/releases"):
            return httpx.Response(429, headers={"Retry-After": "7200"})
        if request.url.path.endswith("/releases"):
            rows = [new, cached]
            if request.url.host == "api.github.com":
                rows = [hosted_release(github)]
            return httpx.Response(200, json=rows)
        downloads.append(str(request.url))
        return httpx.Response(200, json=document(text="GitHub notes"))

    discovery = mock_discovery(tmp_path, monkeypatch, inventory, handler)
    monkeypatch.setattr(discovery.time, "time", lambda: 100)
    monkeypatch.setattr(reseam, "MAX_RESEAM_DOWNLOADS_PER_RUN", 1)
    url = ASSET.replace(SOURCE, community)
    notes = {
        "tag": cached["tag_name"], "url": url, "description": "Cached notes",
        "revision": reseam.reseam_asset_revision(cached, url),
    }
    reconcile_archive(tmp_path, inventory, {community: [dict(cached, _reseam_notes=notes)]})

    assert asyncio.run(discovery.main()) == 0
    # The GitHub API and attachment host are separate origins, even with a one-download budget.
    assert downloads == [ASSET.replace(SOURCE, github)]
    assert json.loads((tmp_path / discovery.PROVIDER_COOLDOWNS_PATH).read_bytes()) == {
        "https://git.reseam.app:443": 7300, "https://api.github.com:443": 7300,
    }
    metadata = json.loads(discovery.METADATA_PATH.read_bytes())["bundles"]
    assert metadata["community-stable"]["patches"]["notes"] == "Cached notes"
    assert metadata["community-dev"]["patches"]["notes"] == "Publisher notes"
    assert metadata["github-stable"]["patches"]["notes"] == "GitHub notes"
    archive = json.loads((tmp_path / "internal/cache/history/archive.json").read_bytes())
    deferred = archive["releases"][stable_id(community, "124")]
    assert "reseam_metadata_attempted_at" not in deferred
    assert not deferred.get("reseam_metadata_checked")


@pytest.mark.parametrize(("status", "headers", "deferred"), [
    (429, {"Retry-After": "7200"}, True),
    (302, {"Retry-After": "0" * 5000 + "7200"}, True),
    (302, {"Retry-After": "9" * 5000}, False),
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "7300"}, True),
    (403, {}, False),
    (200, {"Retry-After": "7200"}, False),
])
def test_attachment_cooldowns_limit_redirects_and_later_downloads(
    tmp_path, monkeypatch, status, headers, deferred
):
    community = "https://git.reseam.app/community/patches"
    older = hosted_release(community, "v0.33.0", 122)
    older["published_at"] = "2026-10-13T12:00:00Z"
    downloads = []

    def handler(request):
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=[hosted_release(community), older])
        downloads.append(str(request.url))
        if len(downloads) == 1:
            return httpx.Response(
                status, headers={**headers, "Location": "/redirected"},
                stream=httpx.ByteStream(json.dumps(document()).encode()),
            )
        return httpx.Response(200, json=document())

    inventory = {"community": {"patches": community}}
    discovery = mock_discovery(tmp_path, monkeypatch, inventory, handler)
    monkeypatch.setattr(discovery.time, "time", lambda: 100)
    assert asyncio.run(discovery.main()) == 0
    handoff = tmp_path / discovery.PROVIDER_COOLDOWNS_PATH
    first = ASSET.replace(SOURCE, community)
    if deferred:
        assert downloads == [first]
        assert json.loads(handoff.read_bytes()) == {"https://git.reseam.app:443": 7300}
    else:
        redirects = ["https://git.reseam.app/redirected"] if status == 302 else []
        assert downloads == [first, *redirects, first.replace("v0.34.0", "v0.33.0")]
        assert not handoff.exists()


def test_discovery_writes_selected_reseam_notes_for_the_catalog(tmp_path, monkeypatch):
    # Exercise optional Git-asset enrichment on a third-party source; the
    # official patches repository now uses its API descriptions directly.
    third_party = "https://git.reseam.app/community/patches"
    inventory = {"reseam": {"patches": third_party}}
    cache = tmp_path / "internal/cache"
    calls = []
    third_party_asset = ASSET.replace(SOURCE, third_party)

    def handler(request):
        calls.append(str(request.url))
        if str(request.url) == third_party_asset:
            return httpx.Response(200, json=document())
        if request.url.path.endswith("/releases"):
            row = hosted_release(third_party)
            draft = dict(row, id=124, draft=True, body="Unpublished draft notes")
            return httpx.Response(200, json=[draft, row])
        raise AssertionError(f"Unexpected request: {request.url}")

    discovery = mock_discovery(tmp_path, monkeypatch, inventory, handler)
    assert asyncio.run(discovery.main()) == 0
    raw = json.loads(
        (cache / "bundles/reseam-patch-bundles/reseam-stable-patches-bundle.json")
        .read_text()
    )
    assert raw["description"] == "- feat: release-specific notes"
    metadata = json.loads((cache / "bundle-run-metadata.json").read_text())["bundles"]
    for alias in ("reseam-stable", "reseam-latest"):
        assert metadata[alias]["patches"]["notes"] == raw["description"]
    archived = json.loads((cache / "history/archive.json").read_text())
    assert archived["releases"][stable_id(third_party, "123")]["changelog"] == raw["description"]
    assert calls.count(third_party_asset) == 1
    historical = json.loads((cache / "history/sources.json").read_text())
    for settings in historical.values():
        historical_raw = json.loads((tmp_path / settings["cache_path"]).read_text())
        assert historical_raw["description"] == raw["description"]


def test_github_release_cdn_redirect_preserves_notes_without_forwarding_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GIT_HOST_TOKENS", '{"github.com":"private-token"}')
    source = "https://github.com/example/patches"
    asset = source + "/releases/download/v0.34.0/patches.json"
    cdn = "https://release-assets.githubusercontent.com/example/patches.json?signature=test"
    calls = []

    def handler(request):
        calls.append(request)
        if str(request.url) == asset:
            assert request.headers.get("Authorization") == "Bearer private-token"
            return httpx.Response(302, headers={"Location": "https://GITHUB.COM:443/canonical"})
        if request.url.path == "/canonical":
            assert request.headers.get("Authorization") == "Bearer private-token"
            return httpx.Response(302, headers={"Location": cdn})
        assert str(request.url) == cdn
        assert "Authorization" not in request.headers
        return httpx.Response(200, json=document(text="CDN release notes"))

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await reseam.fetch_reseam_release_notes(
                client, source, asset, "v0.34.0", tmp_path
            )

    assert asyncio.run(check()) == "CDN release notes"
    assert len(calls) == 3


def test_historical_inputs_keep_native_notes_on_cached_refresh(tmp_path):
    inventory = configure(tmp_path)
    current = release()
    old_tag = "v0.29.0"
    historical = release(old_tag, asset=ASSET.replace("v0.34.0", old_tag))
    historical["id"] = 29
    historical["published_at"] = "2026-10-12T19:15:07Z"
    records = {SOURCE: [current, historical]}
    calls = []

    def handler(request):
        calls.append(str(request.url))
        tag = request.url.path.split("/")[-2]
        return httpx.Response(200, json=document(tag.removeprefix("v"), "Notes " + tag))

    async def enrich():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await reseam.enrich_reseam_releases(client, tmp_path, records)

    asyncio.run(enrich())
    reconcile_archive(tmp_path, inventory, records)
    registry = save_history(tmp_path, inventory, records)
    assert len(registry) == 2
    for settings in registry.values():
        raw = json.loads((tmp_path / settings["cache_path"]).read_text())
        assert raw["description"] == "Notes " + raw["version"]

    # Fresh API pages reuse the archived notes without extra asset downloads.
    records = {SOURCE: [release(), release(old_tag, asset=ASSET.replace("v0.34.0", old_tag))]}
    records[SOURCE][1]["id"] = 29
    asyncio.run(enrich())
    registry = save_history(tmp_path, inventory, records)
    assert len(calls) == 2
    for settings in registry.values():
        raw = json.loads((tmp_path / settings["cache_path"]).read_text())
        assert raw["description"] == "Notes " + raw["version"]

    # The website reads bundle descriptions, not the separate release archive.
    from test_generate_database import fixture, snapshot

    from scripts.generate_database import build_database

    fixture(tmp_path)
    (tmp_path / "config/sources.json").write_text(json.dumps(inventory))
    path, bundles = snapshot(tmp_path, build_database(tmp_path, restore=False))
    assert len(bundles) == 2
    for bundle in bundles:
        detail = json.loads((path / bundle["detail_file"]).read_text())
        assert detail["description"] == "Notes " + bundle["version"]
