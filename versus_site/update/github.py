"""
Read-only release lookups against the fixed repository ``deployment.protocol.REPOSITORY``.

Requests are bounded (timeout, response size, single page) and never follow
redirects, so an optional token is only ever sent to api.github.com.
"""

import json
import urllib.error
import urllib.request
from dataclasses import dataclass

from deployment import protocol

API_ROOT = 'https://api.github.com'
TIMEOUT_SECONDS = 8
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
PER_PAGE = 30


class ReleaseSourceError(Exception):
    """GitHub could not be used. ``message`` is safe to show an admin."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class Release:
    id: int
    tag: str
    name: str
    published_at: str
    html_url: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect())


def _get(path, token):
    url = f'{API_ROOT}/repos/{protocol.REPOSITORY}{path}'
    headers = {
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'versus-update',
    }
    if token:
        headers['Authorization'] = f'Bearer {token}'
    request = urllib.request.Request(url, headers=headers, method='GET')
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise ReleaseSourceError(f'GitHub returned HTTP {response.status}.')
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ReleaseSourceError('GitHub refused access (check the token or rate limit).') from None
        if exc.code == 404:
            raise ReleaseSourceError('Repository or release not found, or it is private and no token is configured.') from None
        raise ReleaseSourceError(f'GitHub returned HTTP {exc.code}.') from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ReleaseSourceError('GitHub could not be reached.') from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise ReleaseSourceError('GitHub response was too large.')
    try:
        return json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise ReleaseSourceError('GitHub returned an unreadable response.') from None


def _release_from(item):
    if not isinstance(item, dict):
        return None
    if item.get('draft') is not False or item.get('prerelease') is not False:
        return None
    rid, tag = item.get('id'), item.get('tag_name')
    if not protocol.is_release_id(rid) or not protocol.is_tag(tag):
        return None
    name = item.get('name') if isinstance(item.get('name'), str) else ''
    published = item.get('published_at') if isinstance(item.get('published_at'), str) else ''
    url = item.get('html_url') if isinstance(item.get('html_url'), str) else ''
    if not url.startswith(f'https://github.com/{protocol.REPOSITORY}/'):
        url = ''
    return Release(id=rid, tag=tag, name=name[:200], published_at=published[:32], html_url=url)


def list_releases(token=''):
    data = _get(f'/releases?per_page={PER_PAGE}', token)
    if not isinstance(data, list):
        raise ReleaseSourceError('GitHub returned an unexpected release list.')
    releases = [r for r in (_release_from(item) for item in data) if r is not None]
    return releases


def resolve_release(release_id, token=''):
    """Return ``(Release, commit)`` for a published stable release, re-fetched by id."""
    if not protocol.is_release_id(release_id):
        raise ReleaseSourceError('Invalid release.')
    release = _release_from(_get(f'/releases/{release_id}', token))
    if release is None or release.id != release_id:
        raise ReleaseSourceError('That release is not a published stable release.')
    # The tag is validated against protocol.TAG_RE, so it is URL-path safe.
    data = _get(f'/commits/{release.tag}', token)
    sha = data.get('sha') if isinstance(data, dict) else None
    if not protocol.is_commit(sha):
        raise ReleaseSourceError('Could not resolve the release to a commit.')
    return release, sha
