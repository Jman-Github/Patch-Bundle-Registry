"""Git-host routing for public and explicitly configured repository authorities.

Behavior follows ReVanced External Bundles HostResolver:
https://github.com/brosssh/revanced-external-bundles/blob/3a59398d667c83cd7033f859f3cb59237da92b3f/src/main/kotlin/me/brosssh/bundles/integrations/HostResolver.kt
Independently implemented for the JSON catalog.
"""

import json
import os
import re
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

if __package__:
    from . import reseam_api, revanced_api
else:
    import reseam_api
    import revanced_api

# Match the project on the encoded API path so a slash in a GitLab project ID
# stays distinct from the start of a pagination cursor.
_GITLAB_RELEASES = re.compile(r"/api/v4/projects/([^/]+)/releases(?:/.*)?")
# Legacy decoded project paths can themselves contain a subgroup named releases.
_DECODED_GITLAB_RELEASES = re.compile(r"/api/v4/projects/([^/]+/.+)/releases(?:/.*)?")
_NAMED_RELEASES = re.compile(r"/(?:api/v[13]/)?repos/([^/]+/[^/]+)/releases(?:/.*)?")
_NUMERIC_RELEASES = re.compile(r"/(?:api/v3/)?repositories/([0-9]+)/releases(?:/.*)?")

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HOSTS = {
    "github.com": "github",
    "gitlab.com": "gitlab",
    "codeberg.org": "gitea",
    "gitea.com": "gitea",
}


def hosts(root=ROOT):
    path = root / "config/git-hosts.json"
    configured = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    result = {**DEFAULT_HOSTS, **configured}
    if any(
        not isinstance(authority, str)
        or authority != authority.lower()
        or urlparse("https://" + authority).netloc != authority
        or "/" in authority
        or "@" in authority
        for authority in result
    ):
        raise ValueError("Git hosts must be lowercase authorities (host or host:port)")
    if any(kind not in {"github", "gitlab", "gitea"} for kind in result.values()):
        raise ValueError("Git host type must be github, gitlab, or gitea")
    return result


def _gitlab_release_project(path):
    if match := _GITLAB_RELEASES.fullmatch(path):
        project = unquote(match[1])
        if "/" in project or (project.isascii() and project.isdecimal()):
            return project
    # Older page checkpoints can contain the project path with its slashes decoded.
    if match := _DECODED_GITLAB_RELEASES.fullmatch(path):
        return unquote(match[1])
    return None


def normalize_source(value, root=ROOT):
    parsed = urlparse(value if "://" in value else "https://" + value)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        raise ValueError("Expected a repository URL without credentials")
    authority = parsed.netloc.lower()
    path = unquote(parsed.path).strip("/")
    if authority == "api.github.com":
        authority, path = "github.com", path.removeprefix("repos/")
    kind = hosts(root).get(authority)
    if kind is None:
        raise ValueError(f"Unsupported git authority: {authority}")
    if kind == "gitlab":
        path = _gitlab_release_project(parsed.path) or (
            path.removeprefix("api/v4/projects/").split("/-/")[0]
        )
    elif kind == "github":
        path = path.removeprefix("api/v3/repos/").removeprefix("repos/")
    else:
        path = path.removeprefix("api/v1/repos/")
    parts = path.removesuffix(".git").split("/")
    if len(parts) < 2 or any(not part or part in {".", ".."} for part in parts):
        raise ValueError("Expected a repository path")
    if kind != "gitlab":
        parts = parts[:2]
    scheme = parsed.scheme if authority != "github.com" else "https"
    return scheme + "://" + authority + "/" + "/".join(parts)


def configured_source_key(value, configured, root):
    """Match a persisted repository URL or API alias to the current inventory."""
    key = value.lower()
    if key not in configured:
        try:
            key = normalize_source(value, root).lower()
        except ValueError:
            return None  # A removed host can still be present in a restored cache.
    return key if key in configured else None


def endpoint(value, releases=True, root=ROOT):
    url = normalize_source(value, root)
    parsed = urlparse(url)
    kind = hosts(root)[parsed.netloc.lower()]
    path = parsed.path.strip("/")
    origin = parsed.scheme + "://" + parsed.netloc
    if kind == "github":
        base = "https://api.github.com" if parsed.netloc == "github.com" else origin + "/api/v3"
        api = base + "/repos/" + path
    elif kind == "gitlab":
        api = origin + "/api/v4/projects/" + quote(path, safe="")
    else:
        api = origin + "/api/v1/repos/" + path
    return api + ("/releases" if releases else "")


def release_origin(url):
    """Compare HTTP release origins independently of hostname case and default ports."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or "@" in parsed.netloc:
        raise ValueError("Invalid release authority")
    port = parsed.port
    host = parsed.netloc.lower()
    if port is not None:
        host = host.rsplit(":", 1)[0]
    else:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, host, port


def track_release_repository(repositories, api_url, *, canonical=False):
    """Track the provider's named and numeric release routes for one inventory."""
    path = urlparse(api_url).path.rstrip("/")
    if match := _NAMED_RELEASES.fullmatch(path) or _NUMERIC_RELEASES.fullmatch(path):
        project = unquote(match[1])
    else:
        project = _gitlab_release_project(path)
    if project is None:
        if repositories and path.startswith((
            "/repos/", "/repositories/", "/api/v3/repos/", "/api/v3/repositories/",
            "/api/v1/repos/", "/api/v4/projects/",
        )):
            raise ValueError("Release pagination left the repository's releases endpoint")
        return repositories
    if "/" in project:
        kind, identifier = "named", project.lower()
    else:
        kind, identifier = "numeric", str(int(project))
    if not canonical and repositories.get(kind, identifier) != identifier:
        raise ValueError("Release pagination changed repository")
    return {**repositories, kind: identifier}


def release_inventory_url(api_url):
    """Return the endpoint that serves and identifies a repository's release pages."""
    if api_url.lower() == reseam_api.GIT_RELEASES_URL.lower():
        return reseam_api.HISTORY_URL
    if api_url.lower() == revanced_api.GIT_RELEASES_URL.lower():
        return revanced_api.HISTORY_URL
    return api_url


def auth_headers(value, root=ROOT):
    parsed = urlparse(normalize_source(value, root))
    kind = hosts(root)[parsed.netloc.lower()]
    tokens = json.loads(os.environ.get("GIT_HOST_TOKENS") or "{}")
    token = tokens.get(parsed.netloc.lower()) or (
        os.environ.get("GH_PAT")
        if parsed.netloc == "github.com"
        else os.environ.get("GITLAB_TOKEN")
        if parsed.netloc == "gitlab.com"
        else None
    )
    headers = {"Accept": "application/json", "User-Agent": "Patch-Bundle-Registry"}
    if token:
        if kind == "gitlab":
            headers["PRIVATE-TOKEN"] = token
        else:
            headers["Authorization"] = "Bearer " + token
    return headers
