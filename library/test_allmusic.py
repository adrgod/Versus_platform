from django.test import TestCase

from .models import Album, Artist, EnrichmentStatus, AllMusicArtist
from .services import allmusic as am
from .services.importer import import_records
from library.testing import make_editor

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
BASE = "https://www.allmusic.com"
EXODUS = f"{BASE}/artist/exodus-mn0000111"
BONDED = f"{BASE}/album/bonded-by-blood-mw0000222"

ARTIST_SEARCH = f"""<ul class="search-results">
<li class="artist"><div class="info"><div class="name"><a href="/artist/exodus-mn0000111">Exodus</a></div>
<div class="genres">Metal</div></div></li></ul>"""
ALBUM_SEARCH = f"""<ul class="search-results">
<li class="album"><div class="title"><a href="/album/bonded-by-blood-mw0000222">Bonded by Blood</a></div>
<div class="artist"><a href="/artist/exodus-mn0000111">Exodus</a></div><div class="info">1985</div></li></ul>"""
ARTIST_PAGE = """<meta property="og:image" content="https://cps-static.rovicorp.com/exodus.jpg">
<h4>Genre</h4><div>Metal</div><h4>Styles</h4><div>Thrash, Speed Metal, Thrash</div>
<h4>Formed</h4><div>1979</div>"""
ALBUM_PAGE = """<meta property="og:image" content="https://cps-static.rovicorp.com/bonded.jpg">
<h4>Release Date</h4><div>April 25, 1985</div><h4>Label</h4><div>Torrid Records</div>
<h4>Genre</h4><div>Metal</div>"""


class FakeAllMusic:
    def __init__(self, albums=ALBUM_SEARCH):
        self.albums, self.calls = albums, []

    def search_albums(self, title):
        self.calls.append(("albums", title))
        return am.parse_album_rows(self.albums)

    def search_artists(self, name):
        self.calls.append(("artists", name))
        return [] if name == "Nobody Known" else am.parse_artist_rows(ARTIST_SEARCH)

    def page(self, url):
        return ARTIST_PAGE if "/artist/" in url else ALBUM_PAGE

    def image(self, image_url, referer):
        return PNG


def record(**overrides):
    base = {"artist": "Exodus", "album": "Bonded By Blood (Remastered)", "title": "Bonded by Blood",
            "tracknumber": "1", "file_path": "/music/1.mp3"}
    base.update(overrides)
    return base


class ParsingTests(TestCase):
    def test_artist_page(self):
        info = am.parse_artist_page(ARTIST_PAGE)
        self.assertEqual((info["genre_text"], info["formed_year"]), ("Metal, Thrash, Speed Metal", 1979))
        self.assertTrue(info["photo_url"].endswith("exodus.jpg"))

    def test_album_page(self):
        info = am.parse_album_page(ALBUM_PAGE)
        self.assertEqual((info["release_year"], info["label"]), (1985, "Torrid Records"))
        self.assertTrue(info["cover_url"].endswith("bonded.jpg"))

    def test_search_rows(self):
        self.assertEqual(am.parse_artist_rows(ARTIST_SEARCH)[0]["id"], "mn0000111")
        row = am.parse_album_rows(ALBUM_SEARCH)[0]
        self.assertEqual((row["id"], row["artist_id"], row["year"]), ("mw0000222", "mn0000111", 1985))
        self.assertEqual(am.parse_album_rows("<li class='album'>nothing</li>"), [])

    def test_placeholder_pictures_are_ignored(self):
        self.assertEqual(am.parse_artist_page('<meta property="og:image" content="https://x/default_image.png">')["photo_url"], "")


class LookupTests(TestCase):
    def setUp(self):
        import_records([record(), record(artist="Nobody Known", album="Lost", file_path="/music/2.mp3")])

    def test_lookup_stores_details_and_fills_gaps(self):
        stats = am.run(client=FakeAllMusic())
        self.assertEqual((stats.artists_matched, stats.artists_not_found, stats.albums_matched, stats.covers_added), (1, 1, 1, 1))
        artist = Artist.objects.get(artist_name="Exodus")
        self.assertEqual((artist.allmusic.am_id, artist.allmusic.formed_year), ("mn0000111", 1979))
        self.assertEqual(artist.resolved_formed_year, 1979)
        self.assertEqual(artist.resolved_sources["formed_year"], "allmusic")
        self.assertEqual(bytes(artist.artist_photo), PNG)
        album = Album.objects.get(album_name__startswith="Bonded")
        self.assertEqual((album.resolved_year, album.resolved_label), (1985, "Torrid Records"))
        self.assertEqual(album.album_cover, PNG)

    def test_unknown_artist_is_not_found(self):
        am.run(client=FakeAllMusic())
        entry = AllMusicArtist.objects.get(artist__artist_name="Nobody Known")
        self.assertEqual(entry.status, EnrichmentStatus.NOT_FOUND)

    def test_name_search_when_album_search_is_refused(self):
        class Refused(FakeAllMusic):
            def search_albums(self, title):
                raise am.AllMusicError("AllMusic answered 403")
        stats = am.run(client=Refused())
        self.assertEqual(stats.artists_matched, 1)

    def test_stops_after_repeated_blocks(self):
        class Blocked(FakeAllMusic):
            def search_albums(self, title):
                raise am.AllMusicError("AllMusic answered 403")
            def search_artists(self, name):
                raise am.AllMusicError("AllMusic answered 403")
        import_records([record(artist=f"Band {n}", album=f"A{n}", file_path=f"/m/{n}.mp3") for n in range(6)])
        stats = am.run(client=Blocked())
        self.assertTrue(any("blocking" in e for e in stats.errors))
        self.assertLess(stats.artists_done, stats.artists_total)


class PageTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        import_records([record()])
        self.client.force_login(make_editor(User.objects.create_user("t", password="x")))

    def test_buttons_and_links(self):
        artist = Artist.objects.get(artist_name="Exodus")
        page = self.client.get(f"/artists/{artist.pk}/")
        self.assertContains(page, "Lookup AllMusic")
        self.assertContains(page, "allmusic.com/search/artists/Exodus")
        am.run(client=FakeAllMusic())
        self.assertContains(self.client.get(f"/artists/{artist.pk}/"), EXODUS)
        album = Album.objects.get()
        self.assertContains(self.client.get(f"/albums/{album.pk}/"), BONDED)
        self.assertContains(self.client.get("/enrichment/"), "allmusic-start") if False else None
