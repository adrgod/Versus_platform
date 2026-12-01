"""Who may do what: anonymous visitors, listeners, editors and superusers."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import Client, TestCase
from django.urls import reverse

from .models import Album, AlbumDocument, AlbumRating, Artist, LibraryState, Track
from .permissions import EDITORS_GROUP, MANAGE_CATALOGUE, can_manage_catalogue, ensure_editors_group
from .services.importer import import_records
from library.testing import make_editor


class EditorsGroupTests(TestCase):
    def test_migrate_creates_the_group_with_the_permission(self):
        group = Group.objects.get(name=EDITORS_GROUP)
        self.assertTrue(group.permissions.filter(codename="manage_catalogue", content_type__app_label="library").exists())

    def test_setup_is_idempotent_and_never_adds_users(self):
        user = get_user_model().objects.create_user("listener", password="x")
        ensure_editors_group()
        ensure_editors_group()
        self.assertEqual(Group.objects.filter(name=EDITORS_GROUP).count(), 1)
        self.assertEqual(Permission.objects.filter(codename="manage_catalogue").count(), 1)
        self.assertFalse(Group.objects.get(name=EDITORS_GROUP).user_set.exists())
        self.assertFalse(can_manage_catalogue(user))

    def test_who_can_manage(self):
        User = get_user_model()
        self.assertTrue(can_manage_catalogue(make_editor(User.objects.create_user("editor", password="x"))))
        self.assertTrue(can_manage_catalogue(User.objects.create_superuser("root", password="x")))
        self.assertFalse(can_manage_catalogue(User.objects.create_superuser("gone", password="x", is_active=False)))
        direct = User.objects.create_user("direct", password="x")
        direct.user_permissions.add(Permission.objects.get(codename="manage_catalogue"))
        self.assertTrue(User.objects.get(pk=direct.pk).has_perm(MANAGE_CATALOGUE))


class AccessMatrixTests(TestCase):
    def setUp(self):
        self.temp_directory = TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.root = Path(self.temp_directory.name) / "music"
        (self.root / "other").mkdir(parents=True)
        track_path = self.root / "track.mp3"
        track_path.write_bytes(b"0123456789abcdef")
        roots_patch = patch("library.repository.get_allowed_roots", return_value=[self.root])
        roots_patch.start()
        self.addCleanup(roots_patch.stop)

        import_records([{
            "artist": "Test Artist", "album": "Test Album", "discnumber": "1", "date": "2001",
            "genre": "Test Genre", "album_cover": None, "title": "Test Track", "tracknumber": "1",
            "length": "120.0", "dq_confidence": 0.8, "file_path": str(track_path),
        }])
        self.artist = Artist.objects.get()
        self.artist.artist_photo = b"\xff\xd8\xff photo"
        self.artist.save()
        self.album = Album.objects.get()
        self.album.album_batch_date = "2026-10-13"
        self.album.save()
        self.track = Track.objects.get()
        self.document = AlbumDocument.objects.create(album=self.album, file_path=str(self.root / "notes.txt"), file_type="txt", text="notes")
        state = LibraryState.load()
        state.source_folder = str(self.root)
        state.save()

        User = get_user_model()
        self.listener = User.objects.create_user("listener", password="x")
        self.editor = make_editor(User.objects.create_user("editor", password="x"))
        self.superuser = User.objects.create_superuser("root", password="x")

    def client_for(self, user):
        client = Client(HTTP_HOST="localhost")
        if user:
            client.force_login(user)
        return client

    def editor_gets(self):
        a, al, t = self.artist.pk, self.album.pk, self.track.pk
        return [
            reverse("library:folder-browser"),
            reverse("library:enrichment"),
            reverse("library:batch-index"),
            reverse("library:batch-detail", args=["20261013"]),
            reverse("library:batch-preview", args=["20261013"]),
            reverse("library:batch-status", args=["20261013"]),
            reverse("library:edit-tags", args=[t]),
            reverse("library:album-edit-tags", args=[al]),
            reverse("library:artist-edit-tags", args=[a]),
        ]

    def editor_posts(self):
        a, al, t = self.artist.pk, self.album.pk, self.track.pk
        return [
            (reverse("library:choose-folder"), {"folder": str(self.root / "other")}),
            (reverse("library:refresh"), {}),
            (reverse("library:read-local-tags"), {"album_id": al}),
            (reverse("library:artist-photo-delete", args=[a]), {}),
            (reverse("library:enrichment-start"), {"album_id": al}),
            (reverse("library:enrichment-stop"), {}),
            (reverse("library:notes-start"), {"album_id": al}),
            (reverse("library:metal-start"), {"album_id": al}),
            (reverse("library:allmusic-start"), {"album_id": al}),
            (reverse("library:discogs-start"), {"album_id": al}),
            (reverse("library:fill-missing"), {}),
            (reverse("library:set-external-id", args=["artist", a]), {"value": "x"}),
            (reverse("library:batch-write", args=["20261013"]), {}),
            (reverse("library:edit-tags", args=[t]), {"title": "Changed"}),
            (reverse("library:confirm-tag-edit", args=[t]), {"title": "Changed"}),
            (reverse("library:album-edit-tags", args=[al]), {}),
            (reverse("library:artist-edit-tags", args=[a]), {}),
        ]

    def listener_gets(self):
        return [
            reverse("library:dashboard"),
            reverse("library:browse"),
            reverse("library:explore"),
            reverse("library:artist-list"),
            reverse("library:artist-detail", args=[self.artist.pk]),
            reverse("library:artist-photo", args=[self.artist.pk]),
            reverse("library:album-list"),
            reverse("library:album-detail", args=[self.album.pk]),
            reverse("library:stream-track", args=[self.track.pk]),
            reverse("library:quality-report"),
            reverse("library:completeness-report"),
            reverse("library:review-list"),
            reverse("library:history"),
            reverse("library:preferences"),
        ]

    def test_anonymous_is_sent_to_login_everywhere(self):
        client = self.client_for(None)
        for url in self.listener_gets() + self.editor_gets():
            with self.subTest(url=url):
                response = client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith("/accounts/login/"))
        for url, data in self.editor_posts() + [(reverse("library:document-include", args=[self.document.pk]), {})]:
            with self.subTest(url=url):
                response = client.post(url, data)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith("/accounts/login/"))

    def test_listener_is_refused_editor_screens_and_actions(self):
        client = self.client_for(self.listener)
        for url in self.editor_gets():
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 403)
        for url, data in self.editor_posts():
            with self.subTest(url=url):
                self.assertEqual(client.post(url, data).status_code, 403)
        response = client.post(
            reverse("library:document-include", args=[self.document.pk]),
            data=json.dumps({"include": False, "title": "Hacked"}), content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_refusal_happens_before_any_side_effect(self):
        clients = [self.client_for(None), self.client_for(self.listener)]
        with patch("library.views.start_scan") as start_scan, \
                patch("library.views.start_batch_write") as start_batch_write, \
                patch("library.views.read_local_tags") as read_local_tags, \
                patch("library.enrichment_service.start_enrichment") as start_enrichment, \
                patch("library.repository.resolve_allowed_folder") as resolve_folder, \
                patch("library.services.artist_photo.remove_photo") as remove_photo:
            for client in clients:
                for url, data in self.editor_posts():
                    client.post(url, data)
                client.get(reverse("library:folder-browser"))
                client.post(
                    reverse("library:document-include", args=[self.document.pk]),
                    data=json.dumps({"include": False}), content_type="application/json",
                )
        for mock in (start_scan, start_batch_write, read_local_tags, start_enrichment, resolve_folder, remove_photo):
            mock.assert_not_called()
        self.assertEqual(LibraryState.load().source_folder, str(self.root))
        self.artist.refresh_from_db()
        self.assertEqual(bytes(self.artist.artist_photo), b"\xff\xd8\xff photo")
        self.document.refresh_from_db()
        self.assertTrue(self.document.use_for_ai)
        self.track.refresh_from_db()
        self.assertEqual(self.track.track_title, "Test Track")

    def test_listener_keeps_playback_browsing_and_personal_features(self):
        client = self.client_for(self.listener)
        for url in self.listener_gets():
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual(client.post(reverse("library:record-play", args=[self.track.pk])).status_code // 100, 2)
        response = client.post(reverse("library:rate", args=["album", self.album.pk]), data=json.dumps({"stars": 8}), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(AlbumRating.objects.filter(user=self.listener, album=self.album, stars=8).exists())
        response = client.post(reverse("library:review-save", args=[self.album.pk]), data=json.dumps({"score": 7, "html": "<p>Good</p>"}), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.post(reverse("library:review-delete", args=[self.album.pk])).status_code // 100, 2)

    def test_editor_and_superuser_reach_editor_screens_and_actions(self):
        for user in (self.editor, self.superuser):
            client = self.client_for(user)
            for url in self.editor_gets():
                with self.subTest(user=user.username, url=url):
                    response = client.get(url)
                    # The fake MP3 cannot be opened, so the track editor sends the editor back to the album.
                    self.assertIn(response.status_code, (200, 302))
                    if response.status_code == 302:
                        self.assertFalse(response["Location"].startswith("/accounts/login/"))
            with patch("library.services.artist_photo.remove_photo") as remove_photo:
                response = client.post(reverse("library:artist-photo-delete", args=[self.artist.pk]))
            self.assertEqual(response.status_code, 302)
            remove_photo.assert_called_once()
            with patch("library.views.start_scan", return_value=True) as start_scan:
                client.post(reverse("library:refresh"))
            start_scan.assert_called_once()
            response = client.post(
                reverse("library:document-include", args=[self.document.pk]),
                data=json.dumps({"include": True}), content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)

    def test_editor_controls_are_hidden_from_listeners(self):
        editor_markers = [
            reverse("library:refresh"), reverse("library:folder-browser"), reverse("library:batch-index"),
            reverse("library:enrichment"), reverse("library:read-local-tags"), reverse("library:fill-missing"),
            reverse("library:artist-photo-delete", args=[self.artist.pk]),
            reverse("library:document-include", args=[self.document.pk]),
            reverse("library:edit-tags", args=[self.track.pk]),
            reverse("library:album-edit-tags", args=[self.album.pk]),
            reverse("library:artist-edit-tags", args=[self.artist.pk]),
        ]
        pages = [
            reverse("library:dashboard"), reverse("library:explore"),
            reverse("library:artist-detail", args=[self.artist.pk]),
            reverse("library:album-detail", args=[self.album.pk]),
            reverse("library:quality-report"), reverse("library:completeness-report"),
        ]
        listener_html = "".join(self.client_for(self.listener).get(url).content.decode() for url in pages)
        editor_html = "".join(self.client_for(self.editor).get(url).content.decode() for url in pages)
        for marker in editor_markers:
            with self.subTest(marker=marker):
                self.assertNotIn(f'"{marker}"', listener_html)
                self.assertIn(f'"{marker}"', editor_html)
        self.assertIn(reverse("library:stream-track", args=[self.track.pk]), listener_html)
