from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import Artist
from .services import artist_photo, enrichment
from library.testing import make_editor

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


class FakeClient:
    def __init__(self, image=JPEG):
        self.image, self.calls = image, []

    def artist_photo(self, relations, name):
        self.calls.append((relations, name))
        return self.image


class FillPhotoTests(TestCase):
    def setUp(self):
        self.artist = Artist.objects.create(artist_name="Exodus")

    def test_stores_a_found_picture(self):
        self.assertTrue(enrichment.fill_artist_photo(FakeClient(), self.artist, [{"type": "wikidata"}]))
        self.artist.refresh_from_db()
        self.assertEqual(bytes(self.artist.artist_photo), JPEG)

    def test_never_replaces_an_existing_picture(self):
        Artist.objects.filter(pk=self.artist.pk).update(artist_photo=b"\x89PNG\r\n\x1a\nmine")
        client = FakeClient()
        self.assertFalse(enrichment.fill_artist_photo(client, self.artist, []))
        self.assertEqual(client.calls, [])

    def test_a_failing_source_does_not_raise(self):
        class Broken:
            def artist_photo(self, *args):
                raise RuntimeError("offline")
        self.assertFalse(enrichment.fill_artist_photo(Broken(), self.artist, []))
        self.assertFalse(enrichment.fill_artist_photo(FakeClient(image=None), self.artist, []))


class FindPhotoTests(TestCase):
    def test_wikidata_image_claim(self):
        relations = [{"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q123"}}]
        entity = {"entities": {"Q123": {"claims": {"P18": [{"mainsnak": {"datavalue": {"value": "Band photo.jpg"}}}]}}}}
        with patch.object(artist_photo.WikidataClient, "entity", return_value=entity), \
             patch.object(artist_photo, "download_image", return_value=JPEG) as download:
            self.assertEqual(artist_photo.find_photo(relations, "Exodus", "ua"), JPEG)
        self.assertIn("Special:FilePath/Band_photo.jpg", download.call_args.args[0])

    def test_other_sources_are_not_used(self):
        relations = [
            {"type": "wikipedia", "url": {"resource": "https://en.wikipedia.org/wiki/Exodus_(band)"}},
            {"type": "free streaming", "url": {"resource": "https://www.deezer.com/artist/6310894"}},
        ]
        with patch.object(artist_photo, "download_image", return_value=JPEG) as download:
            self.assertIsNone(artist_photo.find_photo(relations, "Exodus", "ua"))
        download.assert_not_called()


class PhotoViewTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user("t", password="p"))
        self.artist = Artist.objects.create(artist_name="Exodus")

    def test_page_without_picture(self):
        page = self.client.get(reverse("library:artist-detail", args=[self.artist.pk]))
        self.assertNotContains(page, "artist-photo")
        self.assertEqual(self.client.get(reverse("library:artist-photo", args=[self.artist.pk])).status_code, 404)

    def test_page_and_endpoint_with_picture(self):
        Artist.objects.filter(pk=self.artist.pk).update(artist_photo=JPEG)
        page = self.client.get(reverse("library:artist-detail", args=[self.artist.pk]))
        self.assertContains(page, 'class="artist-photo"')
        image = self.client.get(reverse("library:artist-photo", args=[self.artist.pk]))
        self.assertEqual((image.status_code, image["Content-Type"]), (200, "image/jpeg"))


class SourcePhotoTests(TestCase):
    def setUp(self):
        self.artist = Artist.objects.create(artist_name="Exodus")

    def test_metal_archives_band_page_photo_is_not_the_logo(self):
        from .services import metal_archives as ma
        page = ('<a class="image" id="logo" href="https://www.metal-archives.com/images/1/logo.png?1"><img></a>'
                '<a class="image" id="photo" title="Exodus" href="https://www.metal-archives.com/images/1/photo.jpg?2"><img></a>')
        self.assertEqual(ma.parse_band_page(page)["photo_url"], "https://www.metal-archives.com/images/1/photo.jpg?2")
        self.assertEqual(ma.parse_band_page("<dt>Status:</dt><dd>Active</dd>")["photo_url"], "")

    def test_metal_archives_fills_only_a_missing_picture(self):
        from .services import metal_archives as ma

        class Client:
            def cover(self, url, referer):
                return JPEG
        ma._fill_photo(Client(), self.artist, "https://www.metal-archives.com/images/p.jpg", "ref")
        self.artist.refresh_from_db()
        self.assertEqual(bytes(self.artist.artist_photo), JPEG)
        Artist.objects.filter(pk=self.artist.pk).update(artist_photo=b"\x89PNG\r\n\x1a\nmine")
        ma._fill_photo(Client(), self.artist, "https://www.metal-archives.com/images/p.jpg", "ref")
        self.artist.refresh_from_db()
        self.assertTrue(bytes(self.artist.artist_photo).endswith(b"mine"))

    def test_discogs_uses_the_primary_image_of_the_matching_artist(self):
        from .services import discogs

        class Client:
            downloaded = []

            def artist(self, artist_id):
                return {"images": [{"type": "secondary", "uri": "https://i.discogs/2.jpg"},
                                   {"type": "primary", "uri": "https://i.discogs/1.jpg"}]} if artist_id == 7 else None

            def download(self, url):
                self.downloaded.append(url)
                return JPEG
        client = Client()
        release = {"artists": [{"id": 9, "name": "Somebody Else"}, {"id": 7, "name": "Exodus (2)"}]}
        discogs._fill_artist_photo(client, self.artist, release)
        self.artist.refresh_from_db()
        self.assertEqual(bytes(self.artist.artist_photo), JPEG)
        self.assertEqual(client.downloaded, ["https://i.discogs/1.jpg"])

    def test_discogs_without_a_release_needs_an_exact_name(self):
        from .services import discogs

        class Client:
            def search_artists(self, name):
                return [{"id": 1, "title": "Exodus (2)"}, {"id": 2, "title": "Exodus"}]

            def artist(self, artist_id):
                return {"images": [{"type": "primary", "uri": f"https://i.discogs/{artist_id}.jpg"}]}

            def download(self, url):
                return JPEG if url.endswith("/2.jpg") else b"\xff\xd8\xff-wrong"
        discogs._fill_artist_photo(Client(), self.artist)
        self.artist.refresh_from_db()
        self.assertEqual(bytes(self.artist.artist_photo), JPEG)

    def test_discogs_skips_wide_banner_images(self):
        from .services import discogs
        self.assertFalse(discogs._photo_shaped({"width": 600, "height": 120}))
        self.assertTrue(discogs._photo_shaped({"width": 600, "height": 400}))
        self.assertTrue(discogs._photo_shaped({}))


class RemovePhotoTests(TestCase):
    def setUp(self):
        self.client.force_login(make_editor(get_user_model().objects.create_user("t", password="p")))
        self.artist = Artist.objects.create(artist_name="Exodus", artist_photo=JPEG)

    def test_remove_clears_and_the_same_picture_is_refused_later(self):
        response = self.client.post(reverse("library:artist-photo-delete", args=[self.artist.pk]))
        self.assertEqual(response.status_code, 302)
        self.artist.refresh_from_db()
        self.assertFalse(self.artist.artist_photo)
        self.assertFalse(artist_photo.store_if_missing(self.artist, JPEG))
        self.assertTrue(artist_photo.store_if_missing(self.artist, JPEG + b"other"))

    def test_discogs_moves_on_to_the_next_image(self):
        from .services import discogs
        artist_photo.remove_photo(self.artist)

        class Client:
            def artist(self, artist_id):
                return {"images": [{"type": "primary", "uri": "a"}, {"type": "secondary", "uri": "b"}]}

            def download(self, url):
                return JPEG if url == "a" else JPEG + b"-second"
        discogs._fill_artist_photo(Client(), self.artist, {"artists": [{"id": 1, "name": "Exodus"}]})
        self.artist.refresh_from_db()
        self.assertEqual(bytes(self.artist.artist_photo), JPEG + b"-second")

    def test_wikidata_skips_a_rejected_image(self):
        relations = [{"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q1"}}]
        entity = {"entities": {"Q1": {"claims": {"P18": [
            {"mainsnak": {"datavalue": {"value": "a.jpg"}}}, {"mainsnak": {"datavalue": {"value": "b.jpg"}}}]}}}}
        images = {"a.jpg": JPEG, "b.jpg": JPEG + b"-b"}
        with patch.object(artist_photo.WikidataClient, "entity", return_value=entity), \
             patch.object(artist_photo, "download_image", side_effect=lambda url, ua: images[url.split("FilePath/")[1].split("?")[0]]):
            found = artist_photo.find_photo(relations, "Exodus", "ua", rejected=[artist_photo.digest(JPEG)])
        self.assertEqual(found, JPEG + b"-b")


class SourceLinkTests(TestCase):
    """The artist and album pages link out to MusicBrainz, Metal Archives and Discogs."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_user("linker", password="x"))

    def test_artist_page_links_every_known_source(self):
        from library.models import Artist, MetalArchivesArtist
        artist = Artist.objects.create(artist_name="Linked Band", discogs_id=42)
        MetalArchivesArtist.objects.create(artist=artist, url="https://www.metal-archives.com/bands/Linked/1")
        page = self.client.get(reverse("library:artist-detail", args=[artist.pk])).content.decode()
        self.assertIn("https://www.discogs.com/artist/42", page)
        self.assertIn("https://www.metal-archives.com/bands/Linked/1", page)

    def test_artist_page_without_sources_has_no_links(self):
        from library.models import Artist
        artist = Artist.objects.create(artist_name="Unknown Band")
        page = self.client.get(reverse("library:artist-detail", args=[artist.pk])).content.decode()
        self.assertNotIn("discogs.com/artist", page)
        self.assertIn("https://www.discogs.com/search/?q=Unknown+Band&amp;type=artist", page)
        self.assertIn("metal-archives.com/search?searchString=Unknown+Band", page)
