import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image, PngImagePlugin, TiffImagePlugin

from app import create_app
from app.services.image_privacy_service import (
    ensure_image_gps_private,
    has_gps_metadata,
    sanitize_image_gps,
)


def _jpeg_with_location_marker(path: Path) -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (24, 16), (20, 80, 140)).save(buffer, format="JPEG")
    jpeg = buffer.getvalue()
    comment = b"GPSLatitude=private-test-value"
    segment = b"\xff\xfe" + (len(comment) + 2).to_bytes(2, "big") + comment
    path.write_bytes(jpeg[:2] + segment + jpeg[2:])


class ImagePrivacyTests(unittest.TestCase):
    def test_alternate_static_paths_cannot_bypass_gps_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            static_root = Path(directory)
            image_dir = static_root / 'images' / 'posts'
            image_dir.mkdir(parents=True)
            (static_root / 'alias').symlink_to(image_dir, target_is_directory=True)
            app = create_app('testing')
            app.static_folder = str(static_root)
            for url in (
                '/static/images//posts/gps.jpg',
                '/static/images/./posts/gps.jpg',
                '/static/images/site/../posts/gps.jpg',
                '/static/alias/gps.jpg',
            ):
                with self.subTest(url=url):
                    image_path = image_dir / 'gps.jpg'
                    _jpeg_with_location_marker(image_path)
                    response = app.test_client().get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn(b'GPSLatitude', response.data)
                    response.close()
                    self.assertFalse(has_gps_metadata(image_path))

    def test_png_location_text_is_removed_without_changing_pixels(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'gps.png'
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text('GPSLatitude', 'private-test-value')
            original = Image.new('RGBA', (8, 8), (20, 80, 140, 100))
            original.save(path, pnginfo=metadata)
            ensure_image_gps_private(path)
            self.assertFalse(has_gps_metadata(path))
            with Image.open(path) as cleaned:
                self.assertEqual(original.tobytes(), cleaned.tobytes())

    def test_public_heif_is_sanitized_in_place_without_overwriting_jpeg(self):
        with tempfile.TemporaryDirectory() as directory:
            static_root = Path(directory)
            image_dir = static_root / 'images' / 'posts'
            image_dir.mkdir(parents=True)
            path = image_dir / 'gps.heic'
            exif = Image.Exif()
            exif[0x8825] = {1: 'N', 2: tuple(TiffImagePlugin.IFDRational(n) for n in (35, 0, 0))}
            image = Image.new('RGB', (8, 8), 'red')
            if 'HEIF' not in Image.SAVE:
                self.skipTest('HEIF encoder unavailable')
            image.save(path, format='HEIF', exif=exif.tobytes())
            sibling = path.with_suffix('.jpg')
            image.save(sibling, format='JPEG')
            sibling_bytes = sibling.read_bytes()
            app = create_app('testing')
            app.static_folder = str(static_root)
            for _ in range(2):
                response = app.test_client().get('/posts/images/gps.heic')
                self.assertEqual(response.status_code, 200)
                response.close()
                self.assertTrue(path.exists())
                self.assertFalse(has_gps_metadata(path))
                self.assertEqual(sibling.read_bytes(), sibling_bytes)
            # The maintenance command must also preserve the original HEIF path.
            image.save(path, format='HEIF', exif=exif.tobytes())
            app.config.update(BLOG_IMAGES_DIR=str(image_dir), GALLERY_PHOTOS_DIR=str(static_root / 'empty-gallery'))
            result = app.test_cli_runner().invoke(args=['media-sanitize-existing'])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertTrue(path.exists())
            self.assertFalse(has_gps_metadata(path))
            self.assertEqual(sibling.read_bytes(), sibling_bytes)

    def test_sanitizer_removes_location_without_piexif(self):
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "gps.jpg"
            _jpeg_with_location_marker(image_path)

            self.assertTrue(has_gps_metadata(image_path))
            result = sanitize_image_gps(image_path, overwrite=True)

            self.assertTrue(result.gps_removed)
            self.assertFalse(has_gps_metadata(image_path))
            with Image.open(image_path) as image:
                image.verify()

    def test_changed_public_image_is_checked_again(self):
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "photo.jpg"
            Image.new("RGB", (8, 8), "white").save(image_path)
            ensure_image_gps_private(image_path)

            _jpeg_with_location_marker(image_path)
            result = ensure_image_gps_private(image_path)

            self.assertIsNotNone(result)
            self.assertTrue(result.gps_removed)
            self.assertFalse(has_gps_metadata(image_path))

    def test_public_image_routes_sanitize_before_serving(self):
        with tempfile.TemporaryDirectory() as directory:
            static_root = Path(directory) / "static"
            image_dir = static_root / "images" / "posts"
            gallery_dir = static_root / "gallery_photos"
            image_dir.mkdir(parents=True)
            gallery_dir.mkdir(parents=True)

            requests = {
                "/posts/images/upload.jpg": image_dir / "upload.jpg",
                "/static/images/posts/direct.jpg": image_dir / "direct.jpg",
                "/static/gallery_photos/gallery.jpg": gallery_dir / "gallery.jpg",
            }
            for image_path in requests.values():
                _jpeg_with_location_marker(image_path)

            app = create_app("testing")
            app.static_folder = str(static_root)
            with app.test_client() as client:
                for url, image_path in requests.items():
                    with self.subTest(url=url):
                        response = client.get(url)
                        self.assertEqual(response.status_code, 200)
                        response.close()
                        self.assertFalse(has_gps_metadata(image_path))


if __name__ == "__main__":
    unittest.main()
