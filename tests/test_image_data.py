"""Both legal data URL encodings feed the same bounded native image transport."""

import base64
from pathlib import Path
import sys
import unittest
from urllib.parse import quote_from_bytes

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mdplus_native.image_data import decode_data_image


class ImageDataTests(unittest.TestCase):
    def test_percent_svg_and_base64_svg_produce_identical_bytes(self):
        data = '<svg xmlns="http://www.w3.org/2000/svg"><text>中文+图</text></svg>'.encode("utf-8")
        encoded = base64.b64encode(data).decode("ascii")
        expected = ("image/svg+xml", encoded, "image.svg")
        self.assertEqual(decode_data_image("data:image/svg+xml;charset=utf-8," + quote_from_bytes(data)), expected)
        self.assertEqual(decode_data_image("data:image/svg+xml;base64," + encoded), expected)

    def test_capacity_is_enforced_after_decoding_without_rejecting_legal_boundary(self):
        data = b"\xff" * 31
        self.assertEqual(
            base64.b64decode(decode_data_image("data:image/png," + quote_from_bytes(data), limit=31)[1]), data,
        )
        for value in ("data:image/png," + quote_from_bytes(data + b"x"),
                      "data:image/png;base64," + base64.b64encode(data + b"x").decode()):
            with self.assertRaisesRegex(ValueError, "容量"):
                decode_data_image(value, limit=31)

    def test_invalid_type_parameters_escapes_and_base64_are_rejected(self):
        for value in ("data:text/html,%3Cimg%3E", "data:image/png;broken,abc",
                      "data:image/png,%GG", "data:image/png;base64,abc?",
                      "data:image/png,", "file:///picture.png"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode_data_image(value)


if __name__ == "__main__":
    unittest.main()
