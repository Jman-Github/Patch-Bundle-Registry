"""Compare the current public releases before and after a refresh for Discord."""

import argparse
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx

try:
    from scripts.generate_database import packages_for, public_patch_options, timestamp_rank
except ModuleNotFoundError:
    from generate_database import packages_for, public_patch_options, timestamp_rank

ROOT = Path(__file__).resolve().parents[1]
STRING_SPECIAL = re.compile(r'["\\\x00-\x1f]')


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _notification_options(options):
    rows = public_patch_options(options)
    if not isinstance(rows, list) or len(rows) < 2:
        return rows

    # Recovery projects keyed objects as lists. Only unique keys make order immaterial.
    seen = set()
    for row in rows:
        key = row.get("key") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key.strip() or key in seen:
            return rows
        seen.add(key)
    return sorted(rows, key=lambda row: row["key"])


def notification_inventory(patches):
    """Compare extraction entries and public rows without catalog IDs or app enrichment."""
    generated = {
        "id", "legacy_id", "bundle_id", "source_id", "packages", "metadata_status",
        "patch_metadata_version", "universal",
    }
    serialized = []
    packages = set()
    names = set()
    for patch in patches:
        content = {key: value for key, value in patch.items() if key not in generated}
        if "options" in content:
            content["options"] = _notification_options(content["options"])
        content.setdefault("hidden", False)
        content.setdefault("name", None)
        # Recovery can serialize an omitted universal restriction as JSON null.
        content.setdefault("compatiblePackages", None)
        serialized.append(json.dumps(content, sort_keys=True, ensure_ascii=False))
        names.add(patch.get("name") or "Unnamed patch")
        packages.update(package["name"] for package in packages_for(patch))
    return {
        "fingerprint": hashlib.sha256(json.dumps(sorted(serialized)).encode()).hexdigest(),
        "names": sorted(names), "packages": sorted(packages),
    }


def capture(root):
    manifest_path = root / "database/manifest.json"
    if not manifest_path.exists():
        return {}
    snapshot = read(manifest_path)["snapshot"]
    if not re.fullmatch(r"snapshots/[a-f0-9]{24}", snapshot):
        raise ValueError("Invalid catalog snapshot")
    return capture_snapshot(root / "database" / snapshot)


def history_items(path):
    """Decode one bundle at a time, including pretty-printed and compact histories."""
    decoder = json.JSONDecoder()
    with path.open(encoding="utf-8") as stream:
        buffer = ""
        pos = 0

        def take():
            nonlocal buffer, pos
            if pos >= len(buffer):
                buffer = stream.read(65536)
                pos = 0
                if not buffer:
                    return ""
            char = buffer[pos]
            pos += 1
            return char

        def peek():
            nonlocal buffer, pos
            while True:
                while pos < len(buffer) and buffer[pos] in " \r\n\t":
                    pos += 1
                if pos < len(buffer):
                    return buffer[pos]
                buffer = stream.read(65536)
                pos = 0
                if not buffer:
                    return ""

        def expect(char):
            nonlocal pos
            if peek() != char:
                raise ValueError("Invalid notification history")
            pos += 1

        def string():
            nonlocal pos
            if peek() != '"':
                raise ValueError("Invalid notification history key")
            pos += 1
            raw = ['"']
            escaped = False
            unicode_digits = 0
            while True:
                char = take()
                if not char:
                    raise ValueError("Truncated notification history key")
                raw.append(char)
                if unicode_digits:
                    if char not in "0123456789abcdefABCDEF":
                        raise ValueError("Invalid notification history key")
                    unicode_digits -= 1
                elif escaped:
                    if char == "u":
                        unicode_digits = 4
                    elif char not in '"\\/bfnrt':
                        raise ValueError("Invalid notification history key")
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    try:
                        value = json.loads("".join(raw))
                    except json.JSONDecodeError as exc:
                        raise ValueError("Invalid notification history key") from exc
                    return value
                elif ord(char) < 0x20:
                    raise ValueError("Invalid notification history key")

        def object_entry():
            nonlocal buffer, pos
            if peek() != "{":
                raise ValueError("Invalid notification history entry")
            # Decode complete objects in place. For a split or malformed object,
            # scan once rather than retrying the decoder on ever larger prefixes.
            try:
                value, pos = decoder.raw_decode(buffer, pos)
            except json.JSONDecodeError:
                pass
            else:
                return value
            start = pos
            i = pos
            pieces = []
            stack = []
            in_string = False
            escaped = False
            unicode_digits = 0
            while True:
                if i >= len(buffer):
                    pieces.append(buffer[start:])
                    buffer = stream.read(65536)
                    start = i = 0
                    if not buffer:
                        raise ValueError("Truncated notification history entry")
                    continue
                char = buffer[i]
                if in_string:
                    if unicode_digits:
                        if char not in "0123456789abcdefABCDEF":
                            raise ValueError("Invalid notification history entry")
                        unicode_digits -= 1
                    elif escaped:
                        if char == "u":
                            unicode_digits = 4
                        elif char not in '"\\/bfnrt':
                            raise ValueError("Invalid notification history entry")
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        in_string = False
                    elif ord(char) < 0x20:
                        raise ValueError("Invalid notification history entry")
                elif char == '"':
                    in_string = True
                    # Skip plain string content in long, split entries. Leave
                    # escapes, controls and closing quotes to the scanner.
                    special = STRING_SPECIAL.search(buffer, i + 1)
                    i = special.start() if special else len(buffer)
                    continue
                elif char in "{[":
                    stack.append("}" if char == "{" else "]")
                elif char in "}]":
                    if not stack or stack.pop() != char:
                        raise ValueError("Invalid notification history entry")
                    if not stack:
                        pieces.append(buffer[start : i + 1])
                        pos = i + 1
                        raw = "".join(pieces)
                        try:
                            value, end = decoder.raw_decode(raw)
                        except json.JSONDecodeError as exc:
                            raise ValueError("Invalid notification history entry") from exc
                        if end != len(raw) or not isinstance(value, dict):
                            raise ValueError("Invalid notification history entry")
                        return value
                i += 1

        expect("{")
        seen = set()
        if peek() != "}":
            while True:
                key = string()
                if key in seen:
                    raise ValueError("Duplicate notification history key")
                seen.add(key)
                expect(":")
                yield object_entry()
                if peek() == "}":
                    break
                expect(",")
        expect("}")
        if peek():
            raise ValueError("Trailing content in notification history")


def capture_snapshot(folder):
    sources = {row["id"]: row for row in read(folder / "sources.json") if row["enabled"]}
    app_index = folder / "apps.json"
    app_metadata = (
        {app["package_name"]: app for app in read(app_index)} if app_index.exists() else {}
    )

    def applications(inventory):
        return {
            name: app_metadata.get(name, {}).get("app_name") or name
            for name in inventory["packages"]
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+", name)
        }

    def verified(item):
        return item["bundle"]["metadata_status"] == "verified" or "notification_inventory" in item

    def comparison(item):
        return item.get("notification_inventory") or notification_inventory(item["patches"])

    verified_history = {}
    latest = []
    for item in history_items(folder / "history.json"):
        bundle = item["bundle"]
        if bundle["source_id"] not in sources:
            continue
        if bundle["is_latest"]:
            latest.append(item)
        if not verified(item):
            continue
        category = (bundle["source_id"], bool(bundle["is_prerelease"]))
        previous = verified_history.get(category)
        if previous is None or timestamp_rank(bundle.get("created_at")) > timestamp_rank(
            previous["bundle"].get("created_at")
        ):
            verified_history[category] = item
    releases = {}
    for item in latest:
        bundle = item["bundle"]
        source = sources[bundle["source_id"]]
        available = verified(item)
        inventory = comparison(item) if available else notification_inventory([])
        apps = applications(inventory)
        category = "prerelease" if bundle["is_prerelease"] else "release"
        previous = verified_history.get((source["id"], bool(bundle["is_prerelease"])))
        prior = comparison(previous) if not available and previous is not None else None
        releases[f"{source['id']}/{category}"] = {
            "name": f"{source['namespace']}/{source['repo']}",
            "category": category,
            "url": source.get("url"),
            "release_url": bundle.get("release_url") or source.get("url"),
            "apps": apps,
            "app_urls": {
                package: (
                    "https://f-droid.org/packages/"
                    if info.get("metadata_source") == "fdroid"
                    else "https://apt.izzysoft.de/fdroid/index/apk/"
                    if info.get("metadata_source") == "izzyondroid"
                    else "https://play.google.com/store/apps/details?id="
                )
                + quote(package, safe="")
                for package in apps
                for info in [app_metadata.get(package, {})]
            },
            "previous_apps": applications(prior) if prior is not None else None,
            "version": bundle["version"],
            "verified": available,
            "fingerprint": inventory["fingerprint"],
            "names": inventory["names"],
            "previous_names": prior["names"] if prior is not None else None,
        }
    return releases


def changes(before, after):
    updated, added = [], []
    for key, new in sorted(
        after.items(), key=lambda entry: (entry[1]["name"].casefold(), entry[0])
    ):
        old = before.get(key)
        version_changed = old is None or old["version"] != new["version"]
        patches_changed = bool(
            old and old["verified"] and new["verified"] and old["fingerprint"] != new["fingerprint"]
        )
        populated = bool(old and not old["verified"] and new["verified"])
        if not (version_changed or patches_changed or populated):
            continue
        label = clean(new["name"])
        if new["category"] == "prerelease":
            label += " (prerelease)"
        previous = f"{label} {clean(old['version'])}" if old else "New"
        line = f"{previous} → {label} {clean(new['version'])}"
        if patches_changed:
            line += " (patches updated)"
        elif populated:
            line += " (patch metadata now available)"
        updated.append(line)
        # A newly extracted list is not proof that every patch was newly added.
        previous_names = (
            [] if old is None else (old["names"] if old["verified"] else old.get("previous_names"))
        )
        if new["verified"] and previous_names is not None:
            names = sorted(set(new["names"]) - set(previous_names))
            if names:
                added.append((label, [clean(name) for name in names]))
    return updated, added


def clean(value, limit=300):
    # Keep provider text on one line without letting it inject Discord formatting.
    value = re.sub(r"([\\*_~`|<>\[\]])", r"\\\1", " ".join(str(value).split()))
    truncated = size(value) > limit
    while size(value) > limit - int(truncated):
        value = value[:-1]
    return value.rstrip("\\") + "…" if truncated else value


def size(value):
    return len(value.encode("utf-16-le")) // 2


def link(label, url):
    label = clean(label, 120)
    if not isinstance(url, str):
        return label
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return label
        url = quote(url, safe=":/?&=%#@+;,.-_~")
        if len(url) > 350:
            return label
        return f"[{label}]({url})"
    except ValueError:
        return label


def issue_line(row):
    source = row["source"]
    try:
        parsed = urlsplit(source)
        label = unquote(parsed.path).strip("/") or parsed.hostname or source
    except ValueError:
        label = source
    # Match the named repository links used by the other notification sections.
    return f"• {link(label, source)} — **{clean(row['phase'], 80)}**: {clean(row['error'], 300)}"


def messages(before, after, website, issues=()):
    """Return complete webhook payloads, one rich embed per message."""
    sections = {name: [] for name in ("New Bundles", "Updated Bundles", "New Apps", "New Patches")}
    known_sources = {key.rsplit("/", 1)[0] for key in before}
    known_items = {}
    for key, row in before.items():
        source = key.rsplit("/", 1)[0]
        for field in ("names", "apps"):
            value = row.get(field) if row["verified"] else row.get("previous_" + field)
            if value is not None:
                known_items.setdefault((source, field), set()).update(value)

    def previous_items(source, old, field):
        known = known_items.get((source, field))
        if old is None:
            return known if source in known_sources else set()
        value = old.get(field) if old["verified"] else old.get("previous_" + field)
        # Unknown metadata cannot prove an addition; known channels suppress promotions.
        return None if value is None else set(value) | (known or set())

    announced_sources, announced_apps, announced_patches = set(), set(), set()
    for key, new in sorted(after.items(), key=lambda item: (item[1]["name"].casefold(), item[0])):
        old = before.get(key)
        if not changes({key: old} if old else {}, {key: new})[0]:
            continue
        source = key.rsplit("/", 1)[0]
        label = clean(new["name"], 120)
        category = " (prerelease)" if new["category"] == "prerelease" else ""
        bundle_link = link(new["name"], new.get("url"))
        if source not in known_sources:
            if source not in announced_sources:
                sections["New Bundles"].append(f"• {bundle_link}")
                announced_sources.add(source)
        else:
            previous = clean(old["version"], 90) if old else "New"
            note = ""
            if (
                old
                and old["verified"]
                and new["verified"]
                and old["fingerprint"] != new["fingerprint"]
            ):
                note = " (patches updated)"
            elif old and not old["verified"] and new["verified"]:
                note = " (patch metadata now available)"
            sections["Updated Bundles"].append(
                f"• {bundle_link}{category}: {previous} → {clean(new['version'], 90)}{note}"
            )
        if not new["verified"]:
            continue
        previous_names = previous_items(source, old, "names")
        if previous_names is not None:
            for name in sorted(set(new["names"]) - set(previous_names)):
                identity = (source, name)
                if identity not in announced_patches:
                    sections["New Patches"].append(
                        f"• {link(name, new.get('release_url') or new.get('url'))} ({label})"
                    )
                    announced_patches.add(identity)
        previous_apps = previous_items(source, old, "apps")
        # A baseline from an older script cannot prove that compatibility is new.
        if previous_apps is not None:
            for package, name in sorted(new.get("apps", {}).items()):
                identity = (source, package)
                if package not in previous_apps and identity not in announced_apps:
                    app_url = "https://play.google.com/store/apps/details?id=" + quote(
                        package, safe=""
                    )
                    app_url = new.get("app_urls", {}).get(package, app_url)
                    sections["New Apps"].append(f"• {link(name, app_url)} ({label})")
                    announced_apps.add(identity)
    ordered_issues = sorted(issues, key=lambda row: (row["source"], row["phase"], row["error"]))
    sections["Metadata fallbacks"] = [
        issue_line(row) for row in ordered_issues if row["phase"] == "Metadata fallback"
    ]
    sections["Issues"] = [
        issue_line(row) for row in ordered_issues if row["phase"] != "Metadata fallback"
    ]
    fields = []
    for title, lines in sections.items():
        value = ""
        for line in lines:
            if size(value + line + "\n") > 1024:
                fields.append({"name": title, "value": value.rstrip(), "inline": False})
                value = ""
            value += line + "\n"
        if value:
            fields.append({"name": title, "value": value.rstrip(), "inline": False})
    result = []
    embed = None
    length = 0
    headings = set()
    for field in fields:
        # Discord requires a field name; continuation chunks use an invisible one.
        name = "\u200b" if field["name"] in headings else field["name"]
        field_size = size(name) + size(field["value"])
        if embed is None or len(embed["fields"]) >= 25 or length + field_size > 6000:
            embed = {"title": "Patch Bundle Registry update", "color": 0x79D38A, "fields": []}
            if isinstance(website, str) and link("website", website) != "website":
                embed["url"] = website
            result.append({"embeds": [embed], "allowed_mentions": {"parse": []}})
            length = size(embed["title"])
            headings.clear()
            name = field["name"]
        embed["fields"].append({**field, "name": name})
        headings.add(field["name"])
        length += size(name) + size(field["value"])
    return result


def send(webhook, contents):
    url = httpx.URL(webhook).copy_merge_params({"wait": "true"})
    with httpx.Client(timeout=20) as client:
        for position, content in enumerate(contents):
            if position:
                time.sleep(1)
            for attempt in range(4):
                try:
                    response = client.post(
                        url,
                        json={**content, "allowed_mentions": {"parse": []}},
                    )
                except httpx.HTTPError:
                    raise RuntimeError("Could not deliver the catalog notification") from None
                if response.status_code == 429 and attempt < 3:
                    try:
                        delay = float(response.json()["retry_after"])
                    except (ValueError, KeyError, TypeError):
                        delay = 1
                    if not 0 <= delay <= 60:
                        raise RuntimeError("Discord notification rate limit exceeds retry budget")
                    time.sleep(max(1, delay))
                    continue
                if not response.is_success:
                    raise RuntimeError(f"Discord notification failed (HTTP {response.status_code})")
                break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "notify"))
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--published", type=Path)
    args = parser.parse_args()
    if args.action == "capture":
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        args.baseline.write_text(json.dumps(capture(ROOT)), encoding="utf-8")
        return
    webhook = os.environ.get("WEBHOOK_URL")
    if not webhook:
        return
    try:
        from scripts.refresh_issues import read_issues
    except ModuleNotFoundError:
        from refresh_issues import read_issues
    before = read(args.baseline) if args.baseline.exists() else None
    if before is None or os.environ.get("CATALOG_REFRESH_FAILED") == "true":
        before = after = {}  # No reliable comparison, but still report refresh issues.
    elif args.published is not None:
        after = read(args.published) if args.published.is_file() else before
    else:
        after = capture(ROOT)
    contents = messages(
        before, after, read(ROOT / "config/site.json")["website"], read_issues(ROOT)
    )
    send(webhook, contents)
    print(f"Sent {len(contents)} catalog notification messages.")


if __name__ == "__main__":
    main()
