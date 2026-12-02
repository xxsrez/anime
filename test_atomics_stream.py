import unittest

import atomics_stream


class AtomicsSourceTest(unittest.TestCase):
    def setUp(self):
        self.source = {
            "anime_id": 900_012_301,
            "anime_source": "kinogoo",
            "anime_source_id": "co:123",
            "anime_url": "https://kinogoo.co/123-example-1-sezon.html",
            "episode_id": 1_500_000_042,
            "episode_number": "2",
            "provider_id": "kinogoo-atomics",
            "embed_host": "api.atomics.ws",
            "embed_url": "https://api.atomics.ws/embed/kp/77?season=1&episode=2",
        }

    def test_exact_source_and_catalog_identities_are_required(self):
        self.assertEqual(atomics_stream.source_descriptor(self.source), {
            "embed_url": self.source["embed_url"], "season": 1,
            "episode": "2", "playlist_episode_id": 42,
        })
        for field, value in (
            ("anime_id", 900_012_302), ("anime_source", "other"),
            ("anime_source_id", "123"), ("episode_id", 42),
            ("episode_number", "3"), ("provider_id", "other"),
            ("embed_host", "other"),
            ("anime_url", "https://sub.kinogoo.co/123-example.html"),
        ):
            with self.subTest(field=field, value=value):
                self.assertIsNone(atomics_stream.source_descriptor({**self.source, field: value}))

    def test_similar_hosts_and_ambiguous_urls_are_rejected(self):
        for url in (
            "http://api.atomics.ws/embed/kp/77?season=1&episode=2",
            "https://api.atomics.ws.evil.test/embed/kp/77?season=1&episode=2",
            "https://sub.api.atomics.ws/embed/kp/77?season=1&episode=2",
            "https://user@api.atomics.ws/embed/kp/77?season=1&episode=2",
            "https://api.atomics.ws:443/embed/kp/77?season=1&episode=2",
            "https://api.atomics.ws/embed/kp/77?season=1&episode=2&episode=3",
            "https://api.atomics.ws/embed/kp/77?season=2&episode=2",
            "https://api.atomics.ws/embed/kp/77?season=1&episode=2#other",
            "https://api.atomics.ws/embed/kp/77/extra?season=1&episode=2",
        ):
            with self.subTest(url=url):
                self.assertIsNone(atomics_stream.source_descriptor({**self.source, "embed_url": url}))


if __name__ == "__main__":
    unittest.main()
