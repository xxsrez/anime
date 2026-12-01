#!/usr/bin/env python3
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

import franchise_catalog
import scrape_animego
import server
from scripts import generate_franchise_catalog


class FranchiseCatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "animego.sqlite"
        con = scrape_animego.init_db(self.db_path)
        try:
            self.add_title(con, 2540, "animego", "2540", "О моём перерождении в слизь 3", "Вышел")
            self.add_title(
                con,
                10002222,
                "yummyanime",
                "2222",
                "О моём перерождении в слизь 3",
                "Вышел",
            )
            self.add_title(con, 3220, "animego", "3220", "О моём перерождении в слизь 4", "Онгоинг")
            con.commit()
        finally:
            con.close()
        server.prepare_database(self.db_path)
        server.invalidate_catalog_cache(self.db_path)

    def tearDown(self):
        server.invalidate_catalog_cache(self.db_path)
        server.reset_database_initialization(self.db_path)
        franchise_catalog.reset_cache()
        self.tmpdir.cleanup()

    @staticmethod
    def add_title(con, anime_id, source, source_id, title, status):
        scraped_at = "2026-07-13T00:00:00+00:00"
        con.execute(
            """
            insert into anime(
                id, slug, title, subtitle, url, cover_url, kind, year, status,
                episodes_text, scraped_at, source, source_id
            ) values (?, ?, ?, ?, ?, ?, 'Сериал', ?, ?, '1', ?, ?, ?)
            """,
            (
                anime_id,
                f"slime-{anime_id}",
                title,
                "Tensei Shitara Slime Datta Ken",
                f"https://example.test/anime/{anime_id}",
                f"https://example.test/posters/{anime_id}.jpg",
                "2026" if "4" in title else "2024",
                status,
                scraped_at,
                source,
                source_id,
            ),
        )
        episode_id = anime_id * 100 + 1
        con.execute(
            "insert into episodes(id, anime_id, number, has_video, scraped_at) values (?, ?, '1', 1, ?)",
            (episode_id, anime_id, scraped_at),
        )
        con.execute(
            """
            insert into video_sources(
                anime_id, episode_id, provider_id, provider_title,
                translation_id, translation_title, embed_host, embed_url,
                embed_url_redacted, scraped_at
            ) values (?, ?, 'kodik', 'Kodik', 1, 'Dream Cast',
                      'kodikplayer.com', ?, ?, ?)
            """,
            (
                anime_id,
                episode_id,
                f"https://kodikplayer.com/serial/{anime_id}/fixture/720p?episode=1",
                f"https://kodikplayer.com/serial/{anime_id}/<redacted>/720p",
                scraped_at,
            ),
        )

    def create_user_session(self):
        con = server.connect(self.db_path)
        try:
            user = server.upsert_google_user(
                con,
                {
                    "sub": "franchise-test-user",
                    "email": "franchise@example.com",
                    "email_verified": True,
                    "name": "Franchise Test",
                    "picture": None,
                },
            )
            token, _ = server.create_session(con, user["id"])
            con.commit()
            return user["id"], token
        finally:
            con.close()

    def request(self, path, token=None):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.AnimeHandler)
        httpd.db_path = self.db_path
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {"Cookie": f"{server.SESSION_COOKIE_NAME}={token}"} if token else {}
            con = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
            con.request("GET", path, headers=headers)
            response = con.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def test_curated_definition_has_distinct_release_and_watch_orders(self):
        definition = franchise_catalog.get_definition("tensei-slime")

        self.assertEqual(len(definition["entries"]), 15)
        self.assertEqual(
            [entry["release_order"] for entry in definition["entries"]],
            list(range(1, 16)),
        )
        entries = {entry["key"]: entry for entry in definition["entries"]}
        self.assertLess(entries["oad"]["watch_order"], entries["veldora-diary-1"]["watch_order"])
        self.assertEqual(entries["season-1"]["match"]["anidb"], [13871])

    def test_definition_validation_rejects_malformed_source_and_dates(self):
        raw = json.loads((Path("content/franchises/tensei-slime.json")).read_text())
        malformed_source = dict(raw)
        malformed_source["source"] = "official site"
        with self.assertRaisesRegex(franchise_catalog.FranchiseDataError, "source must be an object"):
            franchise_catalog.validate_definition(malformed_source)

        malformed_date = json.loads(json.dumps(raw))
        malformed_date["entries"][0]["release_date"] = "2018/10/02"
        with self.assertRaisesRegex(franchise_catalog.FranchiseDataError, "must use YYYY-MM-DD"):
            franchise_catalog.validate_definition(malformed_date)

        reversed_dates = json.loads(json.dumps(raw))
        reversed_dates["entries"][0]["release_end_date"] = "2018-01-01"
        with self.assertRaisesRegex(franchise_catalog.FranchiseDataError, "cannot precede"):
            franchise_catalog.validate_definition(reversed_dates)

        skipped_order = json.loads(json.dumps(raw))
        skipped_order["entries"][1]["release_order"] = 99
        with self.assertRaisesRegex(franchise_catalog.FranchiseDataError, "continuous from 1"):
            franchise_catalog.validate_definition(skipped_order)

    def test_definition_validation_requires_sourced_franchise_history(self):
        raw = json.loads((Path("content/franchises/tensei-slime.json")).read_text())
        raw["history"] = {
            "text": "Серия выросла из авторского романа.",
            "sources": [{"title": "Официальный сайт", "url": "https://example.test/history"}],
        }

        validated = franchise_catalog.validate_definition(raw)
        self.assertEqual(validated["history"]["text"], "Серия выросла из авторского романа.")

        missing_sources = json.loads(json.dumps(raw))
        missing_sources["history"]["sources"] = []
        with self.assertRaisesRegex(
            franchise_catalog.FranchiseDataError,
            "history.sources must contain 1 to 3 sources",
        ):
            franchise_catalog.validate_definition(missing_sources)

        insecure_source = json.loads(json.dumps(raw))
        insecure_source["history"]["sources"][0]["url"] = "http://example.test/history"
        with self.assertRaisesRegex(franchise_catalog.FranchiseDataError, "must use https"):
            franchise_catalog.validate_definition(insecure_source)

    def test_bulk_manifest_and_generated_definitions_are_complete(self):
        manifest = json.loads(Path("content/franchise-seeds.json").read_text(encoding="utf-8"))
        definitions = franchise_catalog.load_definitions()
        generated = [
            definition
            for definition in definitions
            if (definition.get("data_origin") or {}).get("provider") == "shikimori"
        ]

        manifest_count = len(manifest["items"])
        self.assertGreaterEqual(manifest_count, 1)
        self.assertEqual(
            [item["rank"] for item in manifest["items"]],
            list(range(1, manifest_count + 1)),
        )
        self.assertEqual(len(generated), manifest_count)
        self.assertGreaterEqual(len(definitions), manifest_count + 1)
        self.assertEqual(
            {item["slug"] for item in manifest["items"]},
            {definition["slug"] for definition in generated},
        )
        self.assertEqual(
            {definition["selection_rank"] for definition in generated},
            set(range(1, manifest_count + 1)),
        )
        self.assertIn("frieren", {definition["slug"] for definition in generated})
        self.assertIn("tsukimichi", {definition["slug"] for definition in generated})
        self.assertGreaterEqual(
            sum(bool(definition.get("history")) for definition in definitions),
            30,
        )
        for definition in generated:
            self.assertGreaterEqual(len(definition["entries"]), 2)
            self.assertTrue(definition.get("guide"))
            self.assertTrue(definition.get("source", {}).get("url"))
            for entry in definition["entries"]:
                self.assertEqual(len(entry["match"]["shikimori"]), 1)
                self.assertTrue(entry.get("summary"))
                self.assertTrue(entry.get("watch_note"))

    def test_graph_mainline_closure_includes_untagged_sequel_only(self):
        graph = {
            "links": [
                {"source_id": 10, "target_id": 11, "relation": "sequel"},
                {"source_id": 10, "target_id": 20, "relation": "side_story"},
                {"source_id": 10, "target_id": 30, "relation": "other"},
            ]
        }

        roles = generate_franchise_catalog.graph_roles(graph, [10])

        self.assertEqual(roles["main"], {10, 11})
        self.assertNotIn(20, roles["main"])
        self.assertNotIn(30, roles["main"])

    def test_generator_fetches_untagged_sequel_without_unioning_side_story(self):
        def anime(anime_id, title, aired_on):
            return {
                "id": str(anime_id),
                "name": title,
                "russian": title,
                "franchise": "fixture",
                "kind": "tv",
                "status": "released",
                "episodes": 12,
                "episodesAired": 12,
                "airedOn": {"date": aired_on},
                "releasedOn": {"date": aired_on},
                "nextEpisodeAt": None,
                "url": f"/animes/{anime_id}",
                "poster": {"originalUrl": f"https://example.test/{anime_id}.jpg"},
            }

        primary = anime(10, "Fixture", "2024-01-01")
        sequel = anime(11, "Fixture 2", "2025-01-01")
        sequel["franchise"] = None

        class FakeClient:
            def franchise_graph(self, anime_id):
                self_outer.assertEqual(anime_id, 10)
                return {
                    "links": [
                        {"source_id": 10, "target_id": 11, "relation": "sequel"},
                        {"source_id": 10, "target_id": 20, "relation": "side_story"},
                    ]
                }

            def franchise_entries(self, franchise):
                self_outer.assertEqual(franchise, "fixture")
                return [primary]

            def anime_entries(self, anime_ids):
                self_outer.assertEqual(set(anime_ids), {11})
                return [sequel]

        self_outer = self
        definition = generate_franchise_catalog.build_definition(
            {
                "rank": 1,
                "slug": "fixture",
                "shikimori_franchise": "fixture",
                "primary_shikimori_id": 10,
                "title": "Fixture",
                "summary": "Fixture summary",
                "guide": "Fixture guide",
            },
            {"updated_at": "2026-07-13"},
            FakeClient(),
            {},
        )

        self.assertEqual(
            [entry["match"]["shikimori"][0] for entry in definition["entries"]],
            [10, 11],
        )
        self.assertEqual(
            [entry["watch_order"] for entry in definition["entries"]],
            [entry["release_order"] for entry in definition["entries"]],
        )

    def test_generator_rejects_graph_sequel_owned_by_another_franchise(self):
        primary = {
            "id": "10",
            "name": "Fixture",
            "russian": "Fixture",
            "franchise": "fixture",
            "kind": "tv",
            "status": "released",
            "episodes": 12,
            "episodesAired": 12,
            "airedOn": {"date": "2024-01-01"},
            "releasedOn": {"date": "2024-01-01"},
            "nextEpisodeAt": None,
            "url": "/animes/10",
            "poster": {"originalUrl": "https://example.test/10.jpg"},
        }
        foreign_sequel = {**primary, "id": "11", "franchise": "another_fixture"}

        class FakeClient:
            def franchise_graph(self, anime_id):
                return {
                    "links": [
                        {"source_id": 10, "target_id": 11, "relation": "sequel"},
                    ]
                }

            def franchise_entries(self, franchise):
                return [primary]

            def anime_entries(self, anime_ids):
                return [foreign_sequel]

        with self.assertRaisesRegex(
            generate_franchise_catalog.GenerationError,
            "graph mainline has foreign franchise tags: 11=another_fixture",
        ):
            generate_franchise_catalog.build_definition(
                {
                    "rank": 1,
                    "slug": "fixture",
                    "shikimori_franchise": "fixture",
                    "primary_shikimori_id": 10,
                    "title": "Fixture",
                    "summary": "Fixture summary",
                    "guide": "Fixture guide",
                },
                {"updated_at": "2026-07-13"},
                FakeClient(),
                {},
            )

    def test_definition_set_rejects_matcher_owned_by_two_entries(self):
        first = franchise_catalog.validate_definition(
            {
                "schema_version": 1,
                "slug": "first-franchise",
                "title": "First",
                "summary": "First summary",
                "entries": [
                    {
                        "key": "first-a",
                        "title": "First A",
                        "release_order": 1,
                        "watch_order": 1,
                        "match": {"shikimori": [123]},
                    },
                    {
                        "key": "first-b",
                        "title": "First B",
                        "release_order": 2,
                        "watch_order": 2,
                        "match": {"shikimori": [124]},
                    },
                ],
            }
        )
        second = franchise_catalog.validate_definition(
            {
                "schema_version": 1,
                "slug": "second-franchise",
                "title": "Second",
                "summary": "Second summary",
                "entries": [
                    {
                        "key": "second-a",
                        "title": "Second A",
                        "release_order": 1,
                        "watch_order": 1,
                        "match": {"shikimori": [123]},
                    },
                    {
                        "key": "second-b",
                        "title": "Second B",
                        "release_order": 2,
                        "watch_order": 2,
                        "match": {"shikimori": [125]},
                    },
                ],
            }
        )

        with self.assertRaisesRegex(franchise_catalog.FranchiseDataError, "belongs to both"):
            franchise_catalog.validate_definition_set([first, second])

    def test_compact_summary_supports_year_only_entries(self):
        summary = franchise_catalog.compact_summary(
            {
                "slug": "year-only",
                "title": "Year only",
                "entries": [
                    {"release_year": 2001, "status": "finished", "story_role": "main"},
                    {"release_year": 2003, "status": "finished", "story_role": "optional"},
                ],
            }
        )

        self.assertEqual(summary["year_range"], "2001 — 2003")

    def test_franchise_detail_matches_canonical_variants_and_keeps_missing_release(self):
        payload = server.get_franchise_detail(
            "tensei-slime",
            self.db_path,
            current_anime_ref="10002222",
        )
        entries = {entry["id"]: entry for entry in payload["entries"]}

        self.assertEqual(payload["entry_count"], 15)
        self.assertIn("веб-роман", payload["history"]["text"])
        self.assertEqual(
            payload["history"]["sources"][0]["url"],
            "https://www.ten-sura.com/about",
        )
        self.assertEqual(entries["season-3"]["catalog_item"]["id"], 2540)
        self.assertEqual(len(entries["season-3"]["catalog_item"]["source_variants"]), 1)
        self.assertTrue(entries["season-3"]["is_current"])
        self.assertEqual(entries["season-1"]["availability"], "not_in_catalog")
        self.assertNotIn("catalog_item", entries["season-1"])
        self.assertEqual(entries["season-4"]["status"], "releasing")
        self.assertEqual(entries["visions-of-coleus"]["kind"], "OVA")

    def test_secondary_source_id_can_match_when_canonical_primary_is_animego(self):
        items = server.get_anime_list(self.db_path)
        source_groups = server.catalog_groups_by_source(items)

        candidates = server.franchise_entry_catalog_candidates(
            {"match": {"sources": ["yummyanime:2222"]}},
            source_groups,
            {},
        )

        self.assertEqual([item["id"] for item in candidates], [2540])

    def test_explicit_provider_id_connects_both_directions_without_aliases(self):
        con = server.connect(self.db_path)
        self.add_title(con, 20024452, 'yummyanime', 'yummyani:24452', 'Монолог фармацевта 3', 'Вышел')
        con.execute("update anime set subtitle='Kusuriya no Hitorigoto 3rd Season', year='2026' where id=20024452")
        con.execute("insert into anime_fields values (20024452, 'Shikimori ID', '61987')")
        con.commit()
        con.close()
        server.invalidate_catalog_cache(self.db_path)
        detail = server.get_anime_detail(20024452, self.db_path)
        self.assertEqual(detail['franchise']['slug'], 'apothecary-diaries')
        franchise = server.get_franchise_detail('apothecary-diaries', self.db_path)
        entry = next(e for e in franchise['entries'] if e['id'] == 'shikimori-61987')
        self.assertEqual(entry['catalog_item']['id'], 20024452)
        self.assertEqual(entry['status'], 'finished')
        self.assertNotIn('status_note', entry)

    def test_apothecary_film_orders_announcement_and_future_catalog_match(self):
        franchise = server.get_franchise_detail('apothecary-diaries', self.db_path)
        film_id = 'shikimori-62844'
        entry = next(item for item in franchise['entries'] if item['id'] == film_id)
        self.assertEqual(entry['availability'], 'not_in_catalog')
        self.assertEqual(entry['kind'], 'Фильм')
        self.assertEqual(entry['release_date'], '2026-12-11')
        self.assertLess(franchise['orders']['release'].index('shikimori-61987'),
                        franchise['orders']['release'].index(film_id))
        self.assertLess(franchise['orders']['watch'].index('shikimori-58514'),
                        franchise['orders']['watch'].index(film_id))
        self.assertLess(franchise['orders']['watch'].index(film_id),
                        franchise['orders']['watch'].index('shikimori-61987'))
        self.assertTrue(any(item['url'] == 'https://kusuriyanohitorigoto.jp/news/2520/'
                            for item in franchise['announcements']))

        con = server.connect(self.db_path)
        self.add_title(con, 20062844, 'yummyanime', 'fixture:62844', 'Монолог фармацевта: фильм', 'Вышел')
        con.execute(
            "update anime set kind='Фильм', year='2026', "
            "subtitle='Kusuriya no Hitorigoto Movie: Bouhi no Hihou' where id=20062844"
        )
        con.execute("insert into anime_fields values (20062844, 'Shikimori ID', '62844')")
        con.commit()
        con.close()
        server.invalidate_catalog_cache(self.db_path)
        detail = server.get_anime_detail(20062844, self.db_path)
        self.assertEqual(detail['franchise']['slug'], 'apothecary-diaries')
        self.assertEqual(detail['franchise']['current_entry_id'], film_id)
        franchise = server.get_franchise_detail('apothecary-diaries', self.db_path)
        entry = next(item for item in franchise['entries'] if item['id'] == film_id)
        self.assertEqual(entry['catalog_item']['id'], 20062844)
        self.assertEqual(entry['status'], 'finished')

    def test_ratings_and_other_namespaces_do_not_become_shikimori_ids(self):
        con = server.connect(self.db_path)
        for label, value in [('Shikimori', '61987'), ('MyAnimeList ID', '61987'), ('Shikimori ID', '0')]:
            con.execute('insert into anime_fields values (2540, ?, ?)', (label, value))
        self.assertEqual(franchise_catalog.external_refs_by_anime_id(con, {2540}), {})
        con.close()

    def test_primary_source_is_kept_when_variants_contain_only_secondary(self):
        con = server.connect(self.db_path)
        context = franchise_catalog.group_match_context(con, {
            'id': 2540, 'source': 'animego', 'source_id': '2540',
            'source_variants': [{'id': 10002222, 'source': 'yummyanime', 'source_id': '2222'}],
        })
        self.assertEqual(context['source_keys'], {'animego:2540', 'yummyanime:2222'})
        con.close()

    def test_verified_identity_merges_spelling_variants_but_not_conflicting_years(self):
        items = [
            {'id': 2019, 'title': 'Аоаси', 'subtitle': 'Ao Ashi', 'year': '2022', 'source': 'animego', 'source_id': '2019', '_canonical_external_refs': ['shikimori:49052']},
            {'id': 10001304, 'title': 'Ао Аси', 'subtitle': 'Ao Ashi', 'year': '2022', 'source': 'yummyanime', 'source_id': '1304', '_canonical_external_refs': ['shikimori:49052']},
        ]
        merged = server.canonicalize_items(items)
        self.assertEqual(len(merged), 1)
        self.assertEqual(set(merged[0]['source_member_ids']), {2019, 10001304})
        items[1]['year'] = '2023'
        self.assertEqual(len(server.canonicalize_items(items)), 2)

    def test_ambiguous_catalog_match_is_rejected_instead_of_ranked(self):
        with self.assertRaisesRegex(
            franchise_catalog.FranchiseDataError,
            "matches multiple canonical catalog groups",
        ):
            server.select_franchise_catalog_candidate(
                [{"id": 1}, {"id": 2}],
                {"key": "ambiguous-release"},
            )

    def test_title_detail_exposes_same_franchise_from_secondary_source(self):
        detail = server.get_anime_detail(10002222, self.db_path)

        self.assertEqual(detail["id"], 2540)
        self.assertEqual(detail["franchise"]["slug"], "tensei-slime")
        self.assertEqual(detail["franchise"]["current_entry_id"], "season-3")

    def test_franchise_api_auth_not_found_and_deep_link(self):
        status, _, _ = self.request("/api/franchises/tensei-slime")
        self.assertEqual(status, 401)

        _, token = self.create_user_session()
        status, _, body = self.request(
            "/api/franchises/tensei-slime?current=10002222",
            token,
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        current = next(entry for entry in payload["entries"] if entry["id"] == "season-3")
        self.assertTrue(current["is_current"])

        status, _, _ = self.request("/api/franchises/not-found", token)
        self.assertEqual(status, 404)
        status, _, body = self.request("/franchises/tensei-slime", token)
        self.assertEqual(status, 200)
        self.assertIn(b'id="franchise-detail-view"', body)


if __name__ == "__main__":
    unittest.main()
