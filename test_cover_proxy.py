import io
import unittest
from unittest.mock import patch

import server


class CoverProxyTest(unittest.TestCase):
    def tearDown(self):
        server.fetch_animego_cover.cache_clear()
        server.fetch_external_image.cache_clear()

    def test_proxy_allows_only_exact_https_hosts(self):
        allowed = "https://shikimori.io/uploads/poster/a.jpg"
        self.assertEqual(server.validate_image_proxy_url(allowed), allowed)
        self.assertEqual(server.validate_image_proxy_url("https://kinogoo.co/uploads/poster.webp"),
                         "https://kinogoo.co/uploads/poster.webp")
        for url in ("http://shikimori.io/a", "https://shikimori.io.evil.test/a",
                    "https://user@shikimori.io/a", "https://shikimori.io:443/a",
                    "https://shikimori.io/a#fragment", "https://127.0.0.1/a",
                    "https://kinogoo.co.evil.test/a", "https://sub.kinogoo.co/a"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                server.validate_image_proxy_url(url)

    def test_generic_proxy_validates_content_and_does_not_follow_redirects(self):
        response = io.BytesIO(b"RIFFtestWEBP")
        response.headers = unittest.mock.Mock()
        response.headers.get_content_type.return_value = "image/webp"
        opener = unittest.mock.Mock()
        opener.open.return_value = response
        with patch.object(server, "public_host_addresses"), patch.object(server, "build_opener", return_value=opener) as factory:
            self.assertEqual(server.fetch_external_image("https://shikimori.io/a"), (b"RIFFtestWEBP", "image/webp"))
        self.assertIsInstance(factory.call_args.args[0], server.NoCoverRedirect)
        response = io.BytesIO(b"not an image")
        response.headers = unittest.mock.Mock()
        response.headers.get_content_type.return_value = "image/webp"
        opener.open.return_value = response
        with patch.object(server, "public_host_addresses"), patch.object(server, "build_opener", return_value=opener):
            with self.assertRaises(ValueError):
                server.fetch_external_image("https://shikimori.io/b")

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
