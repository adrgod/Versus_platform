"""Lookup AllMusic (https://www.allmusic.com): genres and styles, formation year, release year, label, photo and cover.

AllMusic has no official API. This reads the same public pages the site's own search uses, so it is
deliberately gentle: it only runs when asked (a button, never in the background), sends one
request every two seconds with a descriptive User-Agent, and keeps every answer on disk
(``db/allmusic_cache``) so nothing is requested twice. If the site refuses the request (it often
answers 403 to programs) the lookup reports that and stops after a few; it does not try to look
like a browser.

Like every lookup, it only fills gaps: tags and MusicBrainz win (see services/resolver.py), an
album's existing cover is never replaced, and an artist picture is never replaced.
"""
import html as html_lib
import re
import urllib.error
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from library.models import (
    AllMusicAlbum, AllMusicArtist, Album, Artist, ArtistFacet, EnrichmentStatus, FacetKind,
)
from library.services import resolver
from library.services.artist_photo import has_photo, store_if_missing
from library.services.http_cache import CachedJsonClient, ServiceError
from library.services.images import download_image

SOURCE = "allmusic"
BASE_URL = "https://www.allmusic.com/"
NAME_THRESHOLD = 0.85
TITLE_THRESHOLD = 0.85
MAX_PROBES = 6  # albums searched to work out which artist of that name is the right one
MAX_GENRES = 5


class AllMusicError(ServiceError):
    pass


class AllMusicClient(CachedJsonClient):
    base_url = BASE_URL
    service_name = "AllMusic"
    min_interval = 2.0
    cache_name = "allmusic_cache"
    accept = "text/html"
    error_class = AllMusicError

    def _decode(self, raw):
        return {"html": raw.decode("utf-8", "replace")}

    def _search(self, kind, text):
        data = self.get(f"search/{kind}/{urllib.parse.quote(text, safe='')}") or {}
        return data.get("html") or ""

    # -- endpoints -----------------------------------------------------------
    def search_artists(self, name):
        return parse_artist_rows(self._search("artists", name))

    def search_albums(self, title):
        return parse_album_rows(self._search("albums", title))

    def page(self, url):
        """The HTML of an artist or album page on allmusic.com (None when it does not exist)."""
        if not url.startswith(BASE_URL):
            raise AllMusicError(f"Not an AllMusic address: {url}")
        data = self.get(url[len(BASE_URL):]) or {}
        return data.get("html")

    def image(self, image_url, referer):
        self._wait_turn()
        try:
            return download_image(image_url, self.user_agent, referer=referer)
        except (urllib.error.URLError, TimeoutError) as error:
            raise AllMusicError(f"Could not fetch the picture from AllMusic: {error}") from error


# -- reading the pages -----------------------------------------------------------

def _text(fragment):
    fragment = re.sub(r"<!--.*?-->", "", fragment or "", flags=re.S)
    return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _year(text):
    match = re.search(r"\b(1[89]\d\d|20\d\d)\b", text or "")
    return int(match.group(1)) if match else None


def _entry(fragment, kind):
    """(id, absolute url, text) of the first /<kind>/<slug>-<id> link in ``fragment``."""
    pattern = r'<a\b[^>]*?href="((?:https?://(?:www\.)?allmusic\.com)?/%s/[^"]*?-((?:mn|mw)\d+))"[^>]*>(.*?)</a>' % kind
    match = re.search(pattern, fragment or "", flags=re.S)
    if not match:
        return None
    url = urllib.parse.urljoin(BASE_URL, html_lib.unescape(match.group(1)))
    return match.group(2), url, _text(match.group(3))


def _items(html_text, kind):
    return re.split(r'<li\b[^>]*class="[^"]*\b%s\b[^"]*"[^>]*>' % kind, html_text or "")[1:]


def parse_artist_rows(html_text):
    """Artist search results -> [{"id", "name", "url", "genre"}]."""
    rows = []
    for item in _items(html_text, "artist"):
        found = _entry(item, "artist")
        if found:
            genre = re.search(r'class="genres?"[^>]*>(.*?)</div>', item, flags=re.S)
            rows.append({"id": found[0], "url": found[1], "name": found[2], "genre": _text(genre.group(1)) if genre else ""})
    return rows


def parse_album_rows(html_text):
    """Album search results -> [{"id", "url", "title", "artist_id", "artist_name", "year"}]."""
    rows = []
    for item in _items(html_text, "album"):
        album = _entry(item, "album")
        artist = _entry(item, "artist")
        if album and artist:
            rows.append({"id": album[0], "url": album[1], "title": album[2],
                         "artist_id": artist[0], "artist_name": artist[2], "artist_url": artist[1],
                         "year": _year(_text(re.sub(r"<a\b.*?</a>", "", item, flags=re.S)))})
    return rows


def _facts(html_text):
    """Every <h4>Label</h4><div|span>value</div|span> pair on the page -> {"label": "value"} (first wins)."""
    pairs = {}
    for label, value in re.findall(r"<h4[^>]*>\s*(.*?)\s*</h4>\s*<(?:div|span)[^>]*>(.*?)</(?:div|span)>", html_text or "", flags=re.S):
        pairs.setdefault(_text(label).rstrip(":").casefold(), _text(value))
    return pairs


def _picture(html_text):
    """The page's main picture (a photo or a cover), unless it is the site's generic image."""
    match = (re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html_text or "")
             or re.search(r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', html_text or ""))
    url = html_lib.unescape(match.group(1)) if match else ""
    return "" if re.search(r"placeholder|default|logo|no[_-]?image|og_image", url, re.I) else url


def split_names(text):
    """"Black Metal, Folk Metal, Atmospheric Black Metal" -> the distinct names, at most MAX_GENRES."""
    names = []
    for part in re.split(r"[,;/]", text or ""):
        name = part.strip()
        if name and name.casefold() not in {n.casefold() for n in names}:
            names.append(name)
    return names[:MAX_GENRES]


def _genres(pairs):
    return ", ".join(split_names(", ".join(filter(None, (pairs.get("genre"), pairs.get("styles") or pairs.get("style"))))))


def parse_artist_page(html_text):
    pairs = _facts(html_text)
    started = pairs.get("formed") or pairs.get("born") or pairs.get("active") or ""
    return {"genre_text": _genres(pairs), "formed_year": _year(started), "photo_url": _picture(html_text)}


def parse_album_page(html_text):
    pairs = _facts(html_text)
    released = pairs.get("release date") or pairs.get("released") or ""
    if not released:
        span = re.search(r'class="release-date"[^>]*>(.*?)</', html_text or "", flags=re.S)
        released = _text(span.group(1)) if span else ""
    return {"genre_text": _genres(pairs), "release_year": _year(released),
            "label": pairs.get("label", ""), "cover_url": _picture(html_text)}


# -- matching --------------------------------------------------------------------

def _similarity():
    from library.services.enrichment import similarity
    return similarity


def _query_title(title):
    """The album title as AllMusic would list it: without "(Remastered)", "[Deluxe]" and the like."""
    return re.sub(r"\s*[\(\[].*?[\)\]]", "", title or "").strip() or (title or "")


def match_artist(client, artist, albums):
    """(artist dict, note) of the AllMusic artist this is, or (None, why not).

    Names repeat, so the artist's own albums decide: the AllMusic artist that has the most of them
    wins. If the album search is refused or finds nothing, the name alone decides, but only when
    exactly one AllMusic artist carries it.
    """
    similarity = _similarity()
    votes, artists = Counter(), {}
    album_search_error = None
    for album in albums[:MAX_PROBES]:
        try:
            rows = client.search_albums(_query_title(album.album_name))
        except AllMusicError as error:
            album_search_error = error
            break
        for row in rows:
            if (similarity(row["title"], album.album_name) >= TITLE_THRESHOLD
                    and similarity(row["artist_name"], artist.artist_name) >= NAME_THRESHOLD):
                votes[row["artist_id"]] += 1
                artists[row["artist_id"]] = {"id": row["artist_id"], "name": row["artist_name"], "url": row["artist_url"]}
    if votes:
        return artists[votes.most_common(1)[0][0]], ""

    try:
        found = client.search_artists(artist.artist_name)
    except AllMusicError:
        if album_search_error is not None:
            raise album_search_error
        raise
    named = [row for row in found if similarity(row["name"], artist.artist_name) >= NAME_THRESHOLD]
    if len(named) == 1:
        return named[0], ""
    if not named:
        return None, f'No AllMusic artist is named like "{artist.artist_name}"'
    return None, (f'{len(named)} AllMusic artists are named "{artist.artist_name}" and none of '
                  "this artist's albums were found on them")


def match_album(client, band, album):
    """The AllMusic album of ``band`` titled like ``album``, or None."""
    similarity = _similarity()
    rows = [row for row in client.search_albums(_query_title(album.album_name))
            if row["artist_id"] == band["id"] and similarity(row["title"], album.album_name) >= TITLE_THRESHOLD]
    if not rows:
        return None
    rows.sort(key=lambda row: -similarity(row["title"], album.album_name))
    return rows[0]


# -- storing ---------------------------------------------------------------------

@dataclass
class AllMusicStats:
    artists_total: int = 0
    artists_done: int = 0
    artists_matched: int = 0
    artists_not_found: int = 0
    albums_matched: int = 0
    albums_not_found: int = 0
    covers_added: int = 0
    errors: list = field(default_factory=list)
    current: str = ""


def artists_to_look_up(refresh=False, artist_ids=None):
    queryset = Artist.objects.order_by("artist_name")
    if artist_ids is not None:
        return list(queryset.filter(pk__in=artist_ids))
    if refresh:
        return list(queryset)
    done = [EnrichmentStatus.MATCHED, EnrichmentStatus.NOT_FOUND]
    return list(queryset.exclude(allmusic__status__in=done))


def run(*, client=None, refresh=False, artist_ids=None, album_ids=None, progress=None, should_stop=None):
    """Lookup AllMusic for the library, some artists, or only some albums."""
    client = client or AllMusicClient()
    if album_ids:
        artist_ids = sorted(set(Album.objects.filter(pk__in=album_ids).values_list("artist_id", flat=True)))
    artists = artists_to_look_up(refresh=refresh, artist_ids=artist_ids)
    stats = AllMusicStats(artists_total=len(artists))
    blocked_in_a_row = 0
    for artist in artists:
        if should_stop and should_stop():
            break
        if blocked_in_a_row >= 3:
            stats.errors.append("Stopped: AllMusic keeps refusing requests (403), so it is blocking this client.")
            break
        stats.current = artist.artist_name
        if progress:
            progress(stats)
        try:
            look_up_artist(client, artist, stats=stats,
                           refresh=refresh or artist_ids is not None, only_album_ids=album_ids)
        except Exception as error:  # one artist's problem (or a blocked request) must not end the run
            message = str(error) if isinstance(error, AllMusicError) else f"{type(error).__name__}: {error}"
            stats.errors.append(f"{artist.artist_name}: {message}")
            blocked_in_a_row = blocked_in_a_row + 1 if "answered 403" in message else 0
            AllMusicArtist.objects.update_or_create(
                artist=artist, defaults={"status": EnrichmentStatus.ERROR, "note": message[:300]})
        else:
            blocked_in_a_row = 0
        stats.artists_done += 1
    stats.current = ""
    if progress:
        progress(stats)
    return stats


def look_up_artist(client, artist, *, stats=None, refresh=True, only_album_ids=None):
    try:
        return _look_up_artist(client, artist, stats=stats or AllMusicStats(), refresh=refresh, only_album_ids=only_album_ids)
    finally:
        resolver.resolve_for_artist(artist)


def _look_up_artist(client, artist, *, stats, refresh, only_album_ids):
    entry, _ = AllMusicArtist.objects.get_or_create(artist=artist)
    albums = list(artist.album_set.all())
    band, note = match_artist(client, artist, albums)
    now = timezone.now()
    if band is None:
        entry.status, entry.note, entry.enriched_at = EnrichmentStatus.NOT_FOUND, note[:300], now
        entry.save()
        stats.artists_not_found += 1
        return entry
    page = client.page(band["url"])
    if page is None:
        entry.status, entry.note, entry.enriched_at = EnrichmentStatus.NOT_FOUND, "The artist page no longer exists", now
        entry.save()
        stats.artists_not_found += 1
        return entry
    info = parse_artist_page(page)
    with transaction.atomic():
        entry.am_id, entry.url, entry.name = band["id"], band["url"], band["name"][:200]
        entry.genre_text, entry.formed_year = info["genre_text"], info["formed_year"]
        entry.status, entry.note, entry.enriched_at = EnrichmentStatus.MATCHED, "", now
        entry.save()
        _store_genres(artist, info["genre_text"])
    stats.artists_matched += 1
    _fill_photo(client, artist, info["photo_url"], band["url"])

    for album in albums:
        if only_album_ids and album.pk not in only_album_ids:
            continue
        existing = AllMusicAlbum.objects.filter(album=album).first()
        if (not refresh and not only_album_ids and existing
                and existing.status in (EnrichmentStatus.MATCHED, EnrichmentStatus.NOT_FOUND)):
            continue
        try:
            found = _look_up_album(client, band, album, stats)
        except Exception as error:
            message = str(error) if isinstance(error, AllMusicError) else f"{type(error).__name__}: {error}"
            stats.errors.append(f"{artist.artist_name} – {album.album_name}: {message}")
            AllMusicAlbum.objects.update_or_create(
                album=album, defaults={"status": EnrichmentStatus.ERROR, "note": message[:300]})
            continue
        if found:
            stats.albums_matched += 1
        else:
            stats.albums_not_found += 1
    return entry


def _store_genres(artist, genre_text):
    from library.services.enrichment import link_facets

    ArtistFacet.objects.filter(artist=artist, source=SOURCE).delete()
    names = split_names(genre_text)
    link_facets(ArtistFacet, "artist", artist,
                [(FacetKind.GENRE, name, "", "", 100 - 10 * index) for index, name in enumerate(names)],
                source=SOURCE)


def _fill_photo(client, artist, photo_url, referer):
    """Give an artist without a picture the photo of its AllMusic page (never replaces one)."""
    if not photo_url or has_photo(artist):
        return
    try:
        store_if_missing(artist, client.image(photo_url, referer=referer))
    except Exception:  # the lookup's details are still stored
        pass


def _look_up_album(client, band, album, stats):
    entry, _ = AllMusicAlbum.objects.get_or_create(album=album)
    row = match_album(client, band, album)
    now = timezone.now()
    if row is None:
        entry.status, entry.note, entry.enriched_at = EnrichmentStatus.NOT_FOUND, "Not among this artist's albums", now
        entry.save()
        return False
    page = client.page(row["url"])
    if page is None:
        entry.status, entry.note, entry.enriched_at = EnrichmentStatus.NOT_FOUND, "The album page no longer exists", now
        entry.save()
        return False
    info = parse_album_page(page)
    entry.am_id, entry.url, entry.title = row["id"], row["url"], row["title"][:300]
    entry.release_year = info["release_year"] or row["year"]
    entry.label, entry.genre_text = info["label"][:100], info["genre_text"][:300]
    entry.status, entry.note, entry.enriched_at = EnrichmentStatus.MATCHED, "", now
    entry.save()
    if info["cover_url"] and _album_lacks_cover(album):
        try:
            image = client.image(info["cover_url"], referer=row["url"])
        except AllMusicError as error:
            stats.errors.append(f"{album.album_name}: {error}")
            image = None
        if image:
            Album.objects.filter(pk=album.pk).update(album_cover=image)
            album.album_cover = image
            stats.covers_added += 1
    return True


def _album_lacks_cover(album):
    return not Album.objects.filter(pk=album.pk).exclude(album_cover__isnull=True).exclude(album_cover=b"").exists()
