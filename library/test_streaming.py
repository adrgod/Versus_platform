from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import StreamingHttpResponse
from django.test import Client, TestCase
from django.urls import reverse

from . import views
from .models import Track
from .services.importer import import_records

AUDIO = bytes(range(256)) * 4  # 1024 distinct-ish bytes
SIZE = len(AUDIO)


def body(response):
	return b"".join(cast(Iterable[bytes], cast(StreamingHttpResponse, response).streaming_content))


class StreamTrackTests(TestCase):
	def setUp(self):
		temp_directory = TemporaryDirectory()
		self.addCleanup(temp_directory.cleanup)
		self.base = Path(temp_directory.name).resolve()
		self.root = self.base / "music"
		self.root.mkdir()
		self.outside = self.base / "secret.mp3"
		self.outside.write_bytes(b"TOP-SECRET-OUTSIDE-ROOT")
		self.track_path = self.root / "track.mp3"
		self.track_path.write_bytes(AUDIO)

		roots_patch = patch("library.repository.get_allowed_roots", return_value=[self.root])
		roots_patch.start()
		self.addCleanup(roots_patch.stop)

		import_records([{
			"artist": "Stream Artist", "album": "Stream Album", "discnumber": "1", "date": "2001",
			"genre": "Test", "album_cover": None, "title": "Stream Track", "tracknumber": "1",
			"length": "1.0", "dq_confidence": 0.8, "file_path": str(self.track_path),
		}])
		self.track = Track.objects.get()
		self.url = reverse("library:stream-track", args=(self.track.pk,))
		self.user = get_user_model().objects.create_user("listener", password="not-a-real-password")
		self.client = Client(HTTP_HOST="localhost")
		self.client.force_login(self.user)

	def get(self, range_header=None):
		headers = {"HTTP_RANGE": range_header} if range_header is not None else {}
		return self.client.get(self.url, **headers)

	def assertPartial(self, range_header, start, end):
		response = self.get(range_header)
		self.assertEqual(response.status_code, 206, range_header)
		self.assertEqual(response["Content-Range"], f"bytes {start}-{end}/{SIZE}")
		self.assertEqual(response["Content-Length"], str(end - start + 1))
		self.assertEqual(body(response), AUDIO[start:end + 1])

	def assertUnsatisfiable(self, range_header, size=SIZE):
		response = self.get(range_header)
		self.assertEqual(response.status_code, 416, range_header)
		self.assertEqual(response["Content-Range"], f"bytes */{size}")
		self.assertNotIsInstance(response, StreamingHttpResponse)
		self.assertNotIn(b"\x00\x01\x02", response.content)

	def assertUnavailable(self, response):
		self.assertEqual(response.status_code, 404)
		self.assertNotIsInstance(response, StreamingHttpResponse)
		self.assertNotIn(b"SECRET", response.content)
		self.assertNotIn(str(self.base).encode(), response.content)

	def test_full_file_without_range(self):
		response = self.get()
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response["Accept-Ranges"], "bytes")
		self.assertEqual(response["Content-Length"], str(SIZE))
		self.assertEqual(response["Content-Type"], "audio/mpeg")
		self.assertEqual(response["Content-Disposition"], "inline")
		self.assertFalse(response.has_header("Content-Range"))
		self.assertEqual(body(response), AUDIO)

	def test_bounded_ranges(self):
		self.assertPartial("bytes=0-0", 0, 0)
		self.assertPartial("bytes=10-20", 10, 20)
		self.assertPartial(f"bytes=0-{SIZE - 1}", 0, SIZE - 1)
		# An end beyond the file is clamped to the last byte.
		self.assertPartial(f"bytes=1000-{SIZE * 10}", 1000, SIZE - 1)

	def test_open_ended_ranges(self):
		self.assertPartial("bytes=0-", 0, SIZE - 1)
		self.assertPartial("bytes=1000-", 1000, SIZE - 1)
		self.assertPartial(f"bytes={SIZE - 1}-", SIZE - 1, SIZE - 1)

	def test_suffix_ranges(self):
		self.assertPartial("bytes=-1", SIZE - 1, SIZE - 1)
		self.assertPartial("bytes=-24", SIZE - 24, SIZE - 1)
		# A suffix longer than the file returns the whole file.
		self.assertPartial(f"bytes=-{SIZE * 5}", 0, SIZE - 1)

	def test_unsatisfiable_ranges(self):
		for value in (f"bytes={SIZE}-", f"bytes={SIZE}-{SIZE + 10}", "bytes=20-10", "bytes=-0"):
			self.assertUnsatisfiable(value)

	def test_malformed_ranges(self):
		for value in (
			"bytes", "bytes=", "bytes=-", "bytes=--1", "items=0-1", "Bytes=0-1",
			"bytes=0-1,4-5", "bytes=a-b", "bytes=1-x", "bytes=0x10-", "bytes=1.5-2",
			"bytes=+1-2", "bytes=1-+2", "bytes= 1-2", "bytes=1_0-20", "bytes=1 -2",
			"bytes=\u0661-\u0662", "bytes=0-1;", "bytes 0-1",
		):
			self.assertUnsatisfiable(value)

	def test_empty_range_header_is_treated_as_absent(self):
		response = self.get("")
		self.assertEqual(response.status_code, 200)
		self.assertEqual(body(response), AUDIO)

	def test_negative_values_are_rejected(self):
		for value in ("bytes=-5-10", "bytes=5--3", "bytes=-1-", "bytes=--5"):
			self.assertUnsatisfiable(value)

	def test_huge_numbers_do_not_error(self):
		self.assertUnsatisfiable("bytes=" + "9" * 400 + "-")
		self.assertPartial("bytes=5-" + "9" * 400, 5, SIZE - 1)

	def test_empty_file(self):
		self.track_path.write_bytes(b"")
		response = self.get()
		self.assertEqual(response.status_code, 200)
		self.assertEqual(response["Content-Length"], "0")
		self.assertEqual(body(response), b"")
		for value in ("bytes=0-", "bytes=0-0", "bytes=-1"):
			self.assertUnsatisfiable(value, size=0)

	def test_deleted_file_is_404(self):
		self.track_path.unlink()
		self.assertUnavailable(self.get())
		self.assertUnavailable(self.get("bytes=0-1"))

	def test_file_removed_after_allow_check_is_404_not_broken_stream(self):
		self.track_path.unlink()
		with patch("library.views.repository.is_allowed_file", return_value=True):
			self.assertUnavailable(self.get())

	def test_open_failure_is_404(self):
		with patch.object(Path, "open", side_effect=PermissionError("denied")):
			self.assertUnavailable(self.get())

	def test_file_deleted_mid_stream_still_serves_open_handle(self):
		response = self.get("bytes=0-99")
		self.track_path.unlink()
		self.assertEqual(body(response), AUDIO[:100])

	def test_paths_outside_root_are_404(self):
		link = self.root / "link.mp3"
		link.symlink_to(self.outside)
		for candidate in (
			self.outside,
			self.root / ".." / "secret.mp3",
			link,
			self.root,
			self.root / "missing.mp3",
			"",
		):
			Track.objects.update(track_file_path=str(candidate))
			self.assertUnavailable(self.get())
			self.assertUnavailable(self.get("bytes=0-5"))

	def test_unknown_track_is_404(self):
		response = self.client.get(reverse("library:stream-track", args=(999999,)))
		self.assertUnavailable(response)

	def test_requires_login_and_leaks_nothing(self):
		self.client.logout()
		response = self.get("bytes=0-10")
		self.assertEqual(response.status_code, 302)
		self.assertIn("/accounts/login/", response["Location"])
		self.assertNotIsInstance(response, StreamingHttpResponse)
		self.assertEqual(response.content, b"")

	def test_only_get(self):
		self.assertEqual(self.client.post(self.url).status_code, 405)

	def test_parser_unit(self):
		parse = views._parse_byte_range
		self.assertEqual(parse("bytes=0-9", 10), (0, 9))
		self.assertEqual(parse("bytes=-3", 10), (7, 9))
		self.assertEqual(parse("bytes=8-", 10), (8, 9))
		self.assertIsNone(parse("bytes=10-", 10))
		self.assertIsNone(parse("bytes=0-", 0))
		self.assertIsNone(parse("bytes=-", 10))

	def test_ranges_over_int_digit_limit_are_416(self):
		digits = "9" * 5000  # beyond sys.get_int_max_str_digits() default of 4300
		for value in (f"bytes={digits}-", f"bytes=0-{digits}", f"bytes=-{digits}", f"bytes={digits}-{digits}"):
			self.assertUnsatisfiable(value)

	def get_tracking_file(self, range_header=None):
		created = []

		class Recording(views._FileChunks):
			def __init__(self, *args, **kwargs):
				super().__init__(*args, **kwargs)
				created.append(self)

		with patch.object(views, "_FileChunks", Recording):
			response = self.get(range_header)
		self.assertEqual(len(created), 1)
		return response, created[0].file

	def test_closing_unconsumed_response_closes_file(self):
		for range_header in (None, "bytes=0-9"):
			response, audio_file = self.get_tracking_file(range_header)
			self.assertFalse(audio_file.closed)
			response.close()
			self.assertTrue(audio_file.closed)

	def test_fully_consumed_response_closes_file(self):
		response, audio_file = self.get_tracking_file()
		self.assertEqual(body(response), AUDIO)
		self.assertTrue(audio_file.closed)
