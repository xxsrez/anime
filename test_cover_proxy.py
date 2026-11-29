import io
import unittest
from unittest.mock import patch

import server


class CoverProxyTest(unittest.TestCase):
    def tearDown(self):
        server.fetch_animego_cover.cache_clear()

    def test_fixed_origin_no_redirect_and_cache(self):
        response = io.BytesIO(b"RIFFtestWEBP")
        response.headers = unittest.mock.Mock()
        response.headers.get_content_type.return_value = "image/webp"
        opener = unittest.mock.Mock()
        opener.open.return_value = response
        with patch.object(server, "build_opener", return_value=opener) as factory:
            result = server.fetch_animego_cover("65", "659f8e0dae3dc844032465")
            self.assertEqual(result, (b"RIFFtestWEBP", "image/webp"))
            self.assertEqual(server.fetch_animego_cover("65", "659f8e0dae3dc844032465"), result)
        self.assertIsInstance(factory.call_args.args[0], server.NoCoverRedirect)
        self.assertEqual(opener.open.call_count, 1)
        self.assertEqual(opener.open.call_args.args[0].full_url,
                         "https://img.cdngos.com/anime/65/659f8e0dae3dc844032465")

    def test_rejects_untrusted_path_and_non_image(self):
        with self.assertRaises(ValueError):
            server.fetch_animego_cover("..", "659f8e0dae3dc844032465")
        response = io.BytesIO(b"not an image")
        response.headers = unittest.mock.Mock()
        response.headers.get_content_type.return_value = "text/html"
        opener = unittest.mock.Mock()
        opener.open.return_value = response
        with patch.object(server, "build_opener", return_value=opener):
            with self.assertRaises(ValueError):
                server.fetch_animego_cover("65", "659f8e0dae3dc844032465")


if __name__ == "__main__":
    unittest.main()
