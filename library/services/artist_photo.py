"""A picture of the artist (the band or person, never an album cover) from Wikidata.

Metal Archives (services/metal_archives.py), AllMusic (services/allmusic.py) and Discogs (services/discogs.py) add their band
photos the same way, when their own lookups run; a picture is never replaced once there is one.

The image comes from Wikidata's "image" property (P18), reached through the Wikidata link
MusicBrainz stores for the artist, so it is the right band and not a namesake. Other sources
were tried and rejected: Wikipedia's lead image is often an album cover or a logo, and Deezer
answers with an album cover when it has no photo of the artist. An artist with no Wikidata
photo simply gets none. Everything fails soft.
"""
import hashlib
import re
import urllib.parse

from library.services.http_cache import CachedJsonClient, ServiceError
from library.services.images import download_image

WIDE = 640


def digest(image):
    return hashlib.sha1(bytes(image)).hexdigest()


def has_photo(artist):
    from library.models import Artist

    return Artist.objects.filter(pk=artist.pk).exclude(artist_photo__isnull=True).exclude(artist_photo=b"").exists()


def store_if_missing(artist, image):
    """Keep ``image`` as the artist's picture unless it already has one. True when stored."""
    from library.models import Artist

    if not image or has_photo(artist) or digest(image) in (artist.rejected_photos or []):
        return False
    Artist.objects.filter(pk=artist.pk).update(artist_photo=image)
    artist.artist_photo = image
    return True


class PhotoError(ServiceError):
    pass


class _Client(CachedJsonClient):
    min_interval = 0.3
    error_class = PhotoError


class WikidataClient(_Client):
    base_url = "https://www.wikidata.org/"
    service_name = "Wikidata"
    cache_name = "wikidata_cache"

    def entity(self, qid):
        return self.get(f"wiki/Special:EntityData/{qid}.json")


def _relation_urls(relations):
    return [((r.get("url") or {}).get("resource") or "", r.get("type")) for r in relations or [] if r.get("url")]


def _wikidata_images(client, qid):
    entity = ((client.entity(qid) or {}).get("entities") or {}).get(qid) or {}
    urls = []
    for claim in (entity.get("claims") or {}).get("P18", []):
        name = (((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value"))
        if name:
            urls.append("https://commons.wikimedia.org/wiki/Special:FilePath/"
                        f"{urllib.parse.quote(name.replace(' ', '_'))}?width={WIDE}")
    return urls


def _first_image(urls, user_agent, rejected=()):
    for url in urls:
        try:
            image = download_image(url, user_agent)
        except Exception:
            continue
        if image and digest(image) not in rejected:
            return image
    return None


def find_photo(relations, artist_name, user_agent, rejected=()):
    """Image bytes for the artist, or None. ``relations``: MusicBrainz's ``relations`` list."""
    links = _relation_urls(relations)
    for url, kind in links:
        if kind == "wikidata" or "wikidata.org/wiki/" in url:
            qid = url.rstrip("/").rsplit("/", 1)[-1]
            try:
                image = _first_image(_wikidata_images(WikidataClient(user_agent=user_agent), qid), user_agent, rejected)
            except ServiceError:
                image = None
            if image:
                return image
            break
    return None


def remove_photo(artist):
    """Delete the artist's picture and remember it, so the next lookup brings a different one."""
    from library.models import Artist

    current = Artist.objects.filter(pk=artist.pk).values_list("artist_photo", flat=True).first()
    rejected = list(artist.rejected_photos or [])
    if current and digest(current) not in rejected:
        rejected.append(digest(current))
    Artist.objects.filter(pk=artist.pk).update(artist_photo=None, rejected_photos=rejected)
    artist.artist_photo, artist.rejected_photos = None, rejected
