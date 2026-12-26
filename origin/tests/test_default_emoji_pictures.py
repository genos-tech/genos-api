"""The one file of small pictures of the built-in emoji (MIP-3752)."""

import base64
import io
import os
import shutil
import tempfile

from django.core.files.base import ContentFile
from django.test import override_settings
from PIL import Image

from origin.models.common.team_emoji_models import TeamEmojiMaster
from origin.services import emoji_pictures
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/team-emoji/default-pictures/"
CATALOG = "/api/v2/team-emoji/"


def _picture(fmt="PNG", size=(128, 64), frames=1, colour="red"):
    out = io.BytesIO()
    first = Image.new("RGB", size, colour)
    more = [Image.new("RGB", size, "blue") for _ in range(frames - 1)]
    first.save(out, fmt, save_all=bool(more), **({"append_images": more} if more else {}))
    return out.getvalue()


class DefaultEmojiPicturesTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.authenticate()

    def _emoji(self, name, content=None, ext="png", team=None):
        emoji = TeamEmojiMaster(team=team, name=name)
        emoji.image_ext = ext
        emoji.image.save(f"{name}.{ext}", ContentFile(content or _picture()), save=True)
        return emoji

    def _get(self, **headers):
        response = self.client.get(URL, **headers)
        if response.status_code == 200:
            response.body = response.getvalue()
        return response

    def _pictures(self):
        import json

        body = json.loads(self._get().body)
        return body["version"], {
            name: Image.open(io.BytesIO(base64.b64decode(data)))
            for name, data in body["pictures"].items()
        }

    def test_every_built_in_one_small_and_still_under_its_storage_name(self):
        wide = self._emoji("wide")
        moving = self._emoji("moving", _picture("GIF", (200, 200), frames=3), "gif")
        small = self._emoji("small", _picture(size=(32, 32)))

        version, pictures = self._pictures()

        self.assertEqual(version, emoji_pictures.version())
        self.assertEqual(set(pictures), {wide.image.name, moving.image.name, small.image.name})
        self.assertEqual({p.format for p in pictures.values()}, {"WEBP"})
        self.assertEqual(pictures[wide.image.name].width, 105)
        self.assertIn(pictures[wide.image.name].height, (52, 53))
        self.assertEqual(pictures[small.image.name].size, (32, 32))
        self.assertFalse(getattr(pictures[moving.image.name], "is_animated", False))
        red, _, blue = pictures[moving.image.name].convert("RGB").getpixel((5, 5))
        self.assertGreater(red, 200)
        self.assertLess(blue, 60)

    def test_neither_a_teams_own_nor_a_removed_one_is_in_it(self):
        kept = self._emoji("kept")
        self._emoji("ours", team=self.team)
        gone = self._emoji("gone")
        gone.is_deleted = True
        gone.save()

        self.assertEqual(set(self._pictures()[1]), {kept.image.name})

    def test_one_that_cannot_be_read_is_left_out(self):
        kept = self._emoji("kept")
        self._emoji("vector", b"<svg/>", "svg")
        lost = self._emoji("lost")
        os.remove(lost.image.path)

        with self.assertLogs("origin.services.emoji_pictures", "WARNING"):
            self.assertEqual(set(self._pictures()[1]), {kept.image.name})

    def test_made_once_and_again_only_after_a_change(self):
        first = self._emoji("first")
        self._get()
        folder = os.path.join(self.media, emoji_pictures.ROOT)
        [made] = os.listdir(folder)
        os.utime(os.path.join(folder, made), (0, 0))
        self._get()
        self.assertEqual(os.stat(os.path.join(folder, made)).st_mtime, 0)

        second = self._emoji("second")
        self.assertEqual(set(self._pictures()[1]), {first.image.name, second.image.name})
        [remade] = os.listdir(folder)
        self.assertNotEqual(remade, made)

    def test_unchanged_is_not_sent_again(self):
        self._emoji("one")
        etag = self._get()["ETag"]
        response = self._get(HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(response.status_code, 304)
        self.assertEqual(response["Cache-Control"], "private, no-cache")

    def test_the_catalog_names_the_version_and_changes_with_it(self):
        params = {"team_id": str(self.team.team_id)}
        self.assertIsNone(self.client.get(CATALOG, params).json()["defaultPictures"])
        self._emoji("one")
        response = self.client.get(CATALOG, params)
        self.assertEqual(response.json()["defaultPictures"], emoji_pictures.version())
        self.assertEqual(self._get().status_code, 200)

    def test_none_without_built_in_emoji(self):
        self._emoji("ours", team=self.team)
        self.assertEqual(self._get().status_code, 404)

    def test_only_for_a_signed_in_person(self):
        self._emoji("one")
        self.client.logout()
        self.client.credentials()
        self.assertEqual(self.client.get(URL).status_code, 401)

    def test_the_kept_file_is_not_served_as_media(self):
        self._emoji("one")
        self._get()
        path = f"/media/{emoji_pictures.ROOT}/{emoji_pictures.version()}.json"
        with self.assertLogs("origin.views.common.media_views", "WARNING"):
            self.assertEqual(self.client.get(path).status_code, 404)
