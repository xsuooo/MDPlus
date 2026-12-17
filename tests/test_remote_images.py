import base64
import io
import os
from pathlib import Path
import ssl
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from mdplus_native.remote_images import RemoteImageError, RemoteImages, _SafeRedirect, normalize_url

APP = QApplication.instance() or QApplication([])


def image_bytes(width=5, height=3):
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(0xFF123456)
    output = QBuffer()
    output.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(output, "PNG")
    return bytes(output.data())


class Response(io.BytesIO):
    def __init__(self, data, *, headers=None, status=200, url="https://example.test/a.png"):
        super().__init__(data)
        self.headers, self.status, self.url = headers or {}, status, url
        self.read_calls = 0

    def geturl(self):
        return self.url

    def read1(self, size=-1):
        self.read_calls += 1
        return self.read(size)


class Opener:
    def __init__(self, data=None, **options):
        self.data, self.options, self.calls = data or image_bytes(), options, []
        self.responses = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        response = Response(self.data, **self.options)
        self.responses.append(response)
        return response


class RemoteImageTests(unittest.TestCase):
    def test_unicode_url_and_encoded_path_are_normalized_once(self):
        result = normalize_url("HTTPS://例子.test/a%2520b/中文.png?x=%23&name=图#fragment")
        self.assertEqual(result, "https://xn--fsqu00a.test/a%2520b/%E4%B8%AD%E6%96%87.png?x=%23&name=%E5%9B%BE")
        self.assertEqual(normalize_url("https://[::1]:8000/image"), "https://[::1]:8000/image")
        for url in ("file:///C:/test.png", "data:image/png;base64,abc", "//example.test/a", "https://", "https://user@example.test/a", "https://example.test:99999/a", "https://example.test/a\nb", "https://example.test\\@localhost/a"):
            with self.subTest(url=url), self.assertRaises(RemoteImageError):
                normalize_url(url)

    def test_download_freezes_png_and_cache_does_not_expose_mutable_state(self):
        opener = Opener()
        loader = RemoteImages(opener=opener)
        result = loader.resource("https://example.test/a.png#x")
        decoded = QImage.fromData(base64.b64decode(result["dataBase64"]))
        self.assertEqual((decoded.width(), decoded.height()), (5, 3))
        self.assertEqual(decoded.pixelColor(1, 1).name(), "#123456")
        result["dataBase64"] = "changed"
        again = loader.resource("https://example.test/a.png#y")
        self.assertNotEqual(again["dataBase64"], "changed")
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(opener.calls[0][1], 8.0)
        self.assertEqual(opener.calls[0][0].get_header("Accept-encoding"), "identity")
        self.assertTrue(opener.responses[0].closed)

    def test_encoded_limit_rejects_header_before_read_and_stream_overflow(self):
        for options in ({"headers": {"Content-Length": "129"}}, {}):
            opener = Opener(b"a" * 129, **options)
            with self.subTest(options=options), self.assertRaisesRegex(RemoteImageError, "容量"):
                RemoteImages(opener=opener, max_download=128).resource("https://example.test/a")
            self.assertTrue(opener.responses[0].closed)
            if options:
                self.assertEqual(opener.responses[0].read_calls, 0)

    def test_invalid_images_and_decoded_pixel_limit_are_not_cached(self):
        for data, max_decoded in ((b"not an image", 100), (image_bytes(12, 12), 100)):
            opener = Opener(data)
            loader = RemoteImages(opener=opener, max_decoded=max_decoded)
            for _ in range(2):
                with self.assertRaises(RemoteImageError):
                    loader.resource("https://example.test/a")
            self.assertEqual(len(opener.calls), 2)

    def test_socket_and_deadline_timeouts_close_response(self):
        opener = Opener()
        opener.open = lambda *args, **kwargs: (_ for _ in ()).throw(URLError(TimeoutError()))
        with self.assertRaisesRegex(RemoteImageError, "超时"):
            RemoteImages(opener=opener).resource("https://example.test/a")
        opener = Opener()
        ticks = iter((0.0, 0.1, 9.0))
        with self.assertRaisesRegex(RemoteImageError, "超时"):
            RemoteImages(opener=opener, clock=lambda: next(ticks)).resource("https://example.test/a")
        self.assertTrue(opener.responses[0].closed)

    def test_http_and_transfer_failures_preserve_error_meaning(self):
        for options in ({"status": 404}, {"headers": {"Content-Encoding": "gzip"}}, {"headers": {"Content-Length": "-1"}}, {"headers": {"Content-Length": "unknown"}}, {"url": "file:///C:/test.png"}):
            with self.subTest(options=options), self.assertRaises(RemoteImageError):
                RemoteImages(opener=Opener(**options)).resource("https://example.test/a")
        opener = Opener()
        opener.open = lambda *args, **kwargs: (_ for _ in ()).throw(HTTPError("https://example.test/a", 503, "failed", {}, None))
        with self.assertRaisesRegex(RemoteImageError, "503"):
            RemoteImages(opener=opener).resource("https://example.test/a")

    def test_https_uses_verification_and_redirects_validate_targets(self):
        with patch("mdplus_native.remote_images.build_opener") as factory:
            RemoteImages()
        https = factory.call_args.args[1]
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(https._context.check_hostname)
        handler = _SafeRedirect()
        request = Request("https://example.test/a")
        self.assertEqual(handler.redirect_request(request, None, 302, "", {}, "https://other.test/b").full_url, "https://other.test/b")
        for url in ("file:///C:/test.png", "https://secret@other.test/b", "ftp://other.test/b"):
            with self.assertRaises(RemoteImageError):
                handler.redirect_request(request, None, 302, "", {}, url)
        self.assertLessEqual(handler.max_redirections, 5)

    def test_cache_is_bounded_and_large_valid_image_can_bypass_it(self):
        opener = Opener()
        loader = RemoteImages(opener=opener, cache_entries=2)
        for suffix in ("a", "b", "a", "c", "a", "b"):
            loader.resource("https://example.test/" + suffix)
        self.assertEqual(len(opener.calls), 4)
        self.assertLessEqual(len(loader._cache), 2)
        loader = RemoteImages(opener=opener, cache_bytes=1)
        loader.resource("https://example.test/a")
        loader.resource("https://example.test/a")
        self.assertEqual(loader._cache_size, 0)
        self.assertEqual(len(loader._cache), 0)

    def test_self_contained_svg_renders_and_external_dependencies_are_rejected(self):
        template = '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="10">{}</svg>'
        drawing = '<defs><linearGradient id="g"><stop stop-color="red"/></linearGradient></defs><rect width="12" height="10" fill="url(#g)"/>'
        resource = RemoteImages(opener=Opener(template.format(drawing).encode())).resource("https://example.test/a.svg")
        image = QImage.fromData(base64.b64decode(resource["dataBase64"]))
        self.assertEqual((image.width(), image.height()), (12, 10))
        for content in (
            '<image href="file:///C:/private.png"/>',
            '<image href="https://example.test/other.png"/>',
            '<style>rect{fill:url(https://example.test/other.svg)}</style>',
            '<style>@import "https://example.test/style.css";</style>',
            '<rect fill="u\\72l(file:///C:/private.svg)"/>',
            '<script>alert(1)</script>', '<foreignObject/>',
            '<set attributeName="href" to="file:///C:/private.png"/>',
        ):
            with self.subTest(content=content), self.assertRaises(RemoteImageError):
                RemoteImages(opener=Opener(template.format(content).encode())).resource("https://example.test/a.svg")
        for encoding in ("utf-8", "utf-16"):
            xml = '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x "x">]>' + template.format("<text>&x;</text>")
            with self.subTest(encoding=encoding), self.assertRaises(RemoteImageError):
                RemoteImages(opener=Opener(xml.encode(encoding))).resource("https://example.test/a.svg")

    def test_svg_embedded_raster_is_frozen_and_checked(self):
        encoded = base64.b64encode(image_bytes()).decode()
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="12" height="10"><image href="data:image/png;base64,{encoded}" width="5" height="3"/></svg>'
        result = RemoteImages(opener=Opener(svg.encode())).resource("https://example.test/a.svg")
        self.assertFalse(QImage.fromData(base64.b64decode(result["dataBase64"])).isNull())
        with self.assertRaisesRegex(RemoteImageError, "容量"):
            RemoteImages(opener=Opener(svg.encode()), max_decoded=16).resource("https://example.test/a.svg")

    def test_remote_image_failure_cooldown_redirect_deadline_and_library_fast_path(self):
        from urllib.error import HTTPError
        from mdplus_native.images import ImageLibrary

        now = [100.0]

        class FailingOpener:
            def __init__(self):
                self.calls = 0

            def open(self, request, timeout=None):
                self.calls += 1
                raise HTTPError(request.full_url, 404, "Not Found", {}, None)

        opener = FailingOpener()
        loader = RemoteImages(opener=opener, clock=lambda: now[0], failure_cooldown=10.0)
        with self.assertRaisesRegex(RemoteImageError, "404"):
            loader.resource("https://example.test/missing.png")
        with self.assertRaisesRegex(RemoteImageError, "404"):
            loader.resource("https://example.test/missing.png")
        self.assertEqual(opener.calls, 1)
        now[0] += 11.0
        with self.assertRaisesRegex(RemoteImageError, "404"):
            loader.resource("https://example.test/missing.png")
        self.assertEqual(opener.calls, 2)

        # Redirect handler must enforce total deadline across hops.
        handler = _SafeRedirect()
        req = Request("https://example.test/a")
        req._mdplus_clock = lambda: now[0]
        req._mdplus_deadline = now[0] - 0.1
        with self.assertRaises(TimeoutError):
            handler.redirect_request(req, None, 302, "", {}, "https://example.test/b")

        # ImageLibrary.display_resources must recognize mdplus-image tokens of loaded remote URLs.
        lib = ImageLibrary(backend=None, identity="test-fast")
        token = lib.resolve_token("https://example.test/ok.png", None)
        with patch("mdplus_native.images.source_tools", side_effect=AssertionError("fast-path must not invoke Node")):
            res, errs, rem = lib.display_resources("![r](https://example.test/ok.png)\n", None, available={token}, live_urls=[token])
        self.assertEqual((res, errs, rem), ({}, [], []))


if __name__ == "__main__":
    unittest.main()
