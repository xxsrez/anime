#!/usr/bin/env python3
import http.client
import datetime as dt
from contextlib import closing
import io
import json
import os
from pathlib import Path
import random
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
import zipfile

import animego_scans
import scan_observations
import scrape_animego
import server
import title_activity
from scripts import catalog_scan


class AnimeGoScansTest(unittest.TestCase):
    def test_retired_source_keeps_episodes_but_hides_link_and_prefers_live_variant(self):
        self.add_title(701, title="Retired source fixture", playable=True)
        self.add_title(20000701, title="Retired source fixture", source="yummyanime", playable=True)
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set source_retired_at='2026-10-19T00:00:00Z' where id=701")
            con.execute("update anime set url='https://ru.yummyani.me/catalog/item/fixture',source_id='yummyani:701' where id=20000701")
            con.commit()
            task = animego_scans.task_payloads(con, [(701, "stale")])[0]
            self.assertTrue(task["source_retired"])
            self.assertIsNone(task["url"])
            import sync_videos
            import backfill_players
            self.assertNotIn(701, [r["id"] for r in sync_videos.animego_ongoing_rows(con)])
            self.assertNotIn(701, [r["id"] for r in backfill_players.playable_missing_rows(con)])
        server.invalidate_catalog_cache(self.db_path)
        detail = server.get_anime_detail(701, self.db_path)
        self.assertEqual(detail["id"], 20000701)
        self.assertEqual(set(detail["source_member_ids"]), {701, 20000701})
        archived = next(v for v in detail["source_variants"] if v["id"] == 701)
        self.assertIsNone(archived["url"])
        self.assertTrue(archived["source_retired_at"])
        self.assertTrue(any(s["source_anime_id"] == 701 for sources in detail["sources_by_episode"].values() for s in sources))

    def test_browser_recovery_handshake_does_not_fetch_or_mark_item_checked(self):
        self.add_title(3998)
        self.add_title(20026525, source="yummyanime")
        url = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=? where id=20026525", (url,))
            con.commit()
        resolver = Mock(return_value={"id": 20026525, "source": "yummyanime", "url": url})
        job = self.create_job()
        body = {"anime_id": 3998, "error": "AnimeGO HTTP 404", "upstream_status": 404, "episodes": [], "browser_recovery": True}
        args = (self.db_path, job["job"]["id"], job["token"])
        with patch.object(animego_scans.yummy, "parse_modern_detail", side_effect=AssertionError("No server network")):
            result = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS, fallback_resolver=resolver)
            self.assertEqual(result["recovery_task"]["anime_id"], 20026525)
            self.assertEqual(result["recovery_task"]["url"], "https://api.yani.tv/anime/fixture?need_videos=true")
            with closing(server.connect(self.db_path)) as con:
                self.assertEqual(con.execute("select checked_items from animego_scan_jobs where id=?", (job["job"]["id"],)).fetchone()[0], 0)
            episode = {"id": 20026525002, "number": "2", "title": "2 серия"}
            provider = {**self.provider(), "episode_number": "2"}
            body["recovery_response"] = {"response": {"anime_id": 26525}}
            with patch.object(animego_scans.yummy, "parse_modern_payload", return_value=({"id": 20026525}, {}, [episode], [provider])) as parse:
                result = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS, fallback_resolver=resolver)
                parse.assert_called_once_with({"anime_id": 26525}, url)
            self.assertEqual(result["job"]["error_count"], 0)
            self.assertEqual(result["result"]["recovered_source"], "YummyAnime")
            replay = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS, fallback_resolver=resolver)
            self.assertEqual(replay["job"]["checked_items"], 1)

    def test_browser_recovery_rejects_substituted_source_and_reports_fetch_failure(self):
        self.add_title(3998)
        for raw in ({"response": {"anime_id": 1}}, {"response": {"anime_id": 26525, "episodes": {"count": 10**9}}}, None):
            with self.subTest(raw=raw):
                job = self.create_job()
                resolver = Mock(return_value={"id": 20026525, "source": "yummyanime", "url": "https://ru.yummyani.me/catalog/item/fixture"})
                body = {"anime_id": 3998, "error": "HTTP 404", "upstream_status": 404, "episodes": [], "browser_recovery": True}
                if raw is None:
                    body["recovery_error"] = True
                else:
                    body["recovery_response"] = raw
                with patch.object(animego_scans.yummy, "parse_modern_detail", side_effect=AssertionError("No server network")):
                    result = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], body, server.PLAYER_HOSTS, fallback_resolver=resolver)
                self.assertEqual(result["result"]["status"], "failed")
                self.assertEqual(result["job"]["error_count"], 1)
                animego_scans.complete_scan_job(self.db_path, job["job"]["id"], job["token"], {"stopped": True})

    def test_404_recovers_canonical_alternative_without_mixing_source_ids(self):
        self.add_title(3998)
        self.add_title(20026525, source="yummyanime")
        url = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=? where id=20026525", (url,))
            con.commit()
        resolver = Mock(return_value={"id": 20026525, "source": "yummyanime", "url": url})
        job = self.create_job()
        payload = {"anime_id": 3998, "episodes": [], "error": "AnimeGO HTTP 404", "upstream_status": 404}
        episode = {"id": 20026525002, "number": "2", "title": "2 серия"}
        provider = {**self.provider(), "episode_number": "2"}
        with patch.object(animego_scans.yummy, "parse_modern_detail", return_value=({"id": 20026525}, {}, [episode], [provider])) as fetch:
            with self.assertRaises(animego_scans.ScanAuthenticationError):
                animego_scans.submit_scan_result(self.db_path, job["job"]["id"], "wrong", payload, server.PLAYER_HOSTS, fallback_resolver=resolver)
            fetch.assert_not_called()
            result = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], payload, server.PLAYER_HOSTS, fallback_resolver=resolver)
            replay = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], payload, server.PLAYER_HOSTS, fallback_resolver=resolver)
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result["result"]["recovered_source"], "YummyAnime")
        self.assertEqual(result["job"]["error_count"], 0)
        self.assertEqual(result["result"]["new_episode_count"], 1)
        self.assertEqual(replay["result"]["recovered_source"], "YummyAnime")
        self.assertEqual(replay["job"]["checked_items"], 1)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select anime_id from episodes where id=20026525002").fetchone()[0], 20026525)
            self.assertEqual(con.execute("select count(*) from episodes where anime_id=3998").fetchone()[0], 0)
            original = con.execute("select last_error from animego_title_scan_state where anime_id=3998").fetchone()[0]
            self.assertIn("404", original)
            audit = con.execute("select error from animego_scan_job_items where job_id=? and anime_id=3998", (job["job"]["id"],)).fetchone()[0]
            self.assertIn("Recovered via YummyAnime #20026525", audit)

    def test_404_recovery_rejects_changed_identity_and_preserves_failure(self):
        self.add_title(3998)
        resolver = Mock(return_value={"id": 20026525, "source": "yummyanime", "url": "https://ru.yummyani.me/catalog/item/fixture"})
        job = self.create_job()
        payload = {"anime_id": 3998, "episodes": [], "error": "AnimeGO HTTP 404", "upstream_status": 404}
        with patch.object(animego_scans.yummy, "parse_modern_detail", return_value=({"id": 20000001}, {}, [], [])):
            result = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], payload, server.PLAYER_HOSTS, fallback_resolver=resolver)
        self.assertEqual(result["job"]["error_count"], 1)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertIn("recovery failed", result["job"]["last_error"])

    def test_task_payload_includes_card_url_for_metadata_refresh(self):
        self.add_title(701)
        with closing(server.connect(self.db_path)) as con:
            tasks = animego_scans.task_payloads(con, [(701, "stale")])
        self.assertEqual(tasks[0]["url"], "https://animego.me/anime/scan-701-701")

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "anime.sqlite"
        con = scrape_animego.init_db(self.db_path)
        con.close()
        server.prepare_database(self.db_path)
        con = server.connect(self.db_path)
        try:
            self.user = server.upsert_google_user(
                con,
                {
                    "sub": "animego-scanner-user",
                    "email": "scanner@example.test",
                    "email_verified": True,
                    "name": "Scanner User",
                    "picture": None,
                },
            )
            con.commit()
        finally:
            con.close()

    def tearDown(self):
        server.invalidate_catalog_cache(self.db_path)
        server.reset_database_initialization(self.db_path)
        self.tmpdir.cleanup()

    def add_title(
        self,
        anime_id,
        *,
        title=None,
        source="animego",
        status="Онгоинг",
        episodes_text="12",
        playable=False,
        placeholder=False,
    ):
        con = server.connect(self.db_path)
        try:
            con.execute(
                """
                insert into anime (
                    id, slug, title, url, source, source_id, year, status,
                    episodes_text, scraped_at
                ) values (?, ?, ?, ?, ?, ?, '2026', ?, ?, ?)
                """,
                (
                    anime_id,
                    f"scan-{anime_id}",
                    title or f"Scan Title {anime_id}",
                    f"https://animego.me/anime/scan-{anime_id}-{anime_id}",
                    source,
                    str(anime_id),
                    status,
                    episodes_text,
                    animego_scans.iso_timestamp(),
                ),
            )
            if playable or placeholder:
                episode_id = anime_id * 100 + 1
                con.execute(
                    """
                    insert into episodes (
                        id, anime_id, number, title, has_video,
                        unavailable_reason, scraped_at
                    ) values (?, ?, '1', 'Original episode title', ?, ?, ?)
                    """,
                    (
                        episode_id,
                        anime_id,
                        1 if playable else 0,
                        None if playable else "not yet available",
                        animego_scans.iso_timestamp(),
                    ),
                )
                con.execute("insert or ignore into translations(id, title) values (1, 'Dream Cast')")
                con.execute(
                    """
                    insert into video_sources (
                        anime_id, episode_id, provider_id, provider_title,
                        translation_id, translation_title, embed_host,
                        embed_url, embed_url_redacted, scraped_at
                    ) values (?, ?, ?, 'Original provider', 1, 'Dream Cast', ?, ?, ?, ?)
                    """,
                    (
                        anime_id,
                        episode_id,
                        f"provider-{anime_id}",
                        "kodikplayer.com" if playable else None,
                        (
                            f"https://kodikplayer.com/serial/{anime_id}/existing-token/720p"
                            if playable
                            else None
                        ),
                        (
                            f"//kodikplayer.com/serial/{anime_id}/<redacted>/720p"
                            if playable
                            else None
                        ),
                        animego_scans.iso_timestamp(),
                    ),
                )
            con.commit()
        finally:
            con.close()
        server.invalidate_catalog_cache(self.db_path)

    def set_library_state(
        self,
        anime_id,
        *,
        favorite=False,
        watch_status="none",
        not_interested=False,
        updated_at="2026-07-11T10:00:00+00:00",
    ):
        con = server.connect(self.db_path)
        try:
            con.execute(
                """
                insert into user_title_state (
                    user_id, anime_id, is_favorite, watched, watch_status,
                    not_interested, updated_at
                ) values (?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    self.user["id"],
                    anime_id,
                    int(favorite),
                    watch_status,
                    int(not_interested),
                    updated_at,
                ),
            )
            con.commit()
        finally:
            con.close()

    def provider(self, provider_id="kodik-new", translation_id=2):
        embed_url = "https://kodikplayer.com/serial/500/new-secret-token/720p?episode=2"
        return {
            "provider_id": provider_id,
            "provider_title": "Kodik",
            "translation_id": translation_id,
            "translation_title": "New Voice",
            "embed_host": scrape_animego.embed_host(embed_url),
            "embed_url": embed_url,
            "embed_url_redacted": scrape_animego.redact_embed_url(embed_url),
        }

    def result_payload(self, anime_id, episode_id, *, provider=None, title="Client episode"):
        return {
            "anime_id": anime_id,
            "episodes": [
                {
                    "episode": {
                        "id": episode_id,
                        "number": "2",
                        "title": title,
                        "release_label": "today",
                        "episode_type": "episode",
                        "description": "new episode",
                    },
                    "providers": [provider or self.provider()],
                    "unavailable_reason": None,
                }
            ],
        }

    def create_job(self, mode="extended", **kwargs):
        return animego_scans.create_scan_job(
            self.db_path,
            self.user,
            mode,
            origin="http://127.0.0.1:8765",
            **kwargs,
        )

    def listing_html(self, *ids):
        return "".join(
            f'<div class="ani-list__item"><div class="ani-list__item-title">'
            f'<a href="/anime/new-{i}">New {i}</a></div></div>' for i in ids
        )

    def discover(self, job, page, html=None, **extra):
        return animego_scans.discover_scan_titles(
            self.db_path, job["job"]["id"], job["token"],
            {"page": page, "html": html, **extra},
        )

    def test_failed_discovered_title_does_not_block_completion(self):
        job = self.create_job()
        self.discover(job, 1, self.listing_html(701))
        args = (self.db_path, job["job"]["id"], job["token"])
        error = {"anime_id": 701, "message": "title fetch failed"}
        body = {"anime_id": 701, "episodes": [], "error": error["message"]}

        failed = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS)
        replay = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS)
        self.assertEqual(failed["result"]["status"], "failed")
        self.assertEqual(replay["result"]["status"], "already_processed")
        self.assertTrue(self.discover(job, 2, not_found=True)["done"])
        with self.assertRaisesRegex(ValueError, "unassigned anime_id"):
            animego_scans.complete_scan_job(
                *args, {"errors": [{"anime_id": 999, "message": "not assigned"}]}
            )

        completed = animego_scans.complete_scan_job(*args, {"errors": [error]})
        self.assertEqual(completed["job"]["status"], "completed")
        self.assertEqual(completed["job"]["checked_items"], 1)
        self.assertEqual(completed["job"]["error_count"], 1)
        self.assertEqual(
            animego_scans.complete_scan_job(*args, {"errors": [error]})["job"],
            completed["job"],
        )
        with closing(server.connect(self.db_path)) as con:
            self.assertIsNone(con.execute("select 1 from anime where id=701").fetchone())
            run = con.execute("select status from content_update_runs").fetchone()
            self.assertEqual(run["status"], "partial")

    def test_unplayable_discovery_marks_incomplete_and_replays_error(self):
        job = self.create_job()
        self.discover(job, 1, self.listing_html(701))
        args = (self.db_path, job["job"]["id"], job["token"])
        body = {"anime_id": 701, "episodes": [], "metadata_error": "неполная проверка"}
        result = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS)
        replay = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertEqual(result["job"]["error_count"], 1)
        self.assertEqual(replay["result"]["item_status"], "failed")
        self.assertEqual(replay["result"]["error"], "неполная проверка")

    def test_stopping_after_failed_discovery_keeps_error_count(self):
        job = self.create_job()
        self.discover(job, 1, self.listing_html(701))
        args = (self.db_path, job["job"]["id"], job["token"])
        error = {"anime_id": 701, "message": "title fetch failed"}
        animego_scans.submit_scan_result(
            *args, {"anime_id": 701, "episodes": [], "error": error["message"]},
            server.PLAYER_HOSTS,
        )

        stopped = animego_scans.complete_scan_job(*args, {"stopped": True, "errors": [error]})
        self.assertEqual(stopped["job"]["status"], "stopped")
        self.assertEqual(stopped["job"]["checked_items"], 1)
        self.assertEqual(stopped["job"]["error_count"], 1)

    def test_stopping_can_record_an_unprocessed_discovery_error(self):
        job = self.create_job()
        self.discover(job, 1, self.listing_html(701))
        args = (self.db_path, job["job"]["id"], job["token"])
        invalid = self.result_payload(701, 0)
        with self.assertRaisesRegex(ValueError, "episode id"):
            animego_scans.submit_scan_result(*args, invalid, server.PLAYER_HOSTS)
        error = {"anime_id": 701, "message": "unrecognized detail page"}
        stopped = animego_scans.complete_scan_job(*args, {"stopped": True, "errors": [error]})
        self.assertEqual(stopped["job"]["status"], "stopped")
        self.assertEqual(stopped["job"]["checked_items"], 0)
        self.assertEqual(stopped["job"]["error_count"], 1)
        self.assertEqual(animego_scans.complete_scan_job(*args, {"stopped": True, "errors": [error]}), stopped)

    def test_stopping_after_rejected_discovery_result_without_summary_errors(self):
        job = self.create_job()
        self.discover(job, 1, self.listing_html(701))
        args = (self.db_path, job["job"]["id"], job["token"])
        invalid = self.result_payload(701, 0)
        with self.assertRaisesRegex(ValueError, "episode id"):
            animego_scans.submit_scan_result(*args, invalid, server.PLAYER_HOSTS)
        stopped = animego_scans.complete_scan_job(*args, {"stopped": True})
        self.assertEqual(stopped["job"]["status"], "stopped")

    def test_discovery_creates_playable_draft_atomically_and_replays(self):
        job = self.create_job()
        self.assertEqual(job["job"]["status"], "running")
        listing = self.listing_html(701, 702)
        found = self.discover(job, 1, listing)
        self.assertEqual(len(found["tasks"]), 2)
        self.assertEqual(self.discover(job, 1, listing), found)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select count(*) from anime").fetchone()[0], 0)
        body = self.result_payload(701, 70101)
        body["detail_html"] = '<h1>New title</h1><div class="description">Source description</div>'
        body["episodes"][0]["providers"].append({
            **self.provider("unsupported-player"), "embed_url": "https://unsupported.example/player"
        })
        first = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], body, server.PLAYER_HOSTS)
        self.assertEqual(first["result"]["new_episode_count"], 1)
        self.assertEqual(first["result"]["status"], "failed")
        again = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], body, server.PLAYER_HOSTS)
        self.assertEqual(again["result"]["status"], "already_processed")
        self.assertEqual(again["result"]["item_status"], "failed")
        animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], {"anime_id": 702, "episodes": []}, server.PLAYER_HOSTS)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select editorial_status from anime where id=701").fetchone()[0], "needs_review")
            self.assertEqual(con.execute("select description from anime where id=701").fetchone()[0], "Source description")
            self.assertIsNone(con.execute("select 1 from anime where id=702").fetchone())
            self.assertEqual(con.execute("select count(*) from video_sources").fetchone()[0], 1)
            self.assertEqual(con.execute("pragma foreign_key_check").fetchall(), [])
        item = server.catalog_api_item(server.get_catalog_items(self.db_path)[0])
        self.assertEqual(item["editorial_status"], "needs_review")
        self.assertTrue(self.discover(job, 2, not_found=True)["done"])
        result = animego_scans.complete_scan_job(self.db_path, job["job"]["id"], job["token"], {})
        self.assertEqual(result["job"]["checked_items"], 2)
        self.assertEqual(result["job"]["error_count"], 1)

    def test_unreadable_discovered_card_does_not_block_following_titles(self):
        job = self.create_job()
        self.discover(job, 1, self.listing_html(701, 702))
        args = (self.db_path, job["job"]["id"], job["token"])
        body = {**self.result_payload(701, 70101), "detail_html": "<html>unrecognized page</html>"}
        result = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS)
        replay = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertIn("карточку AnimeGO", result["result"]["error"])
        self.assertEqual(replay["result"]["error"], result["result"]["error"])
        self.assertEqual(replay["job"]["checked_items"], 1)

        body = {**self.result_payload(702, 70201), "detail_html": "<h1>Following title</h1>"}
        self.assertEqual(animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS)["result"]["status"], "completed")
        self.assertTrue(self.discover(job, 2, not_found=True)["done"])
        completed = animego_scans.complete_scan_job(*args)["job"]
        self.assertEqual((completed["status"], completed["checked_items"], completed["error_count"]), ("completed", 2, 1))
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select id from anime order by id").fetchall()[0][0], 702)
            self.assertIsNone(con.execute("select 1 from episodes where id=70101").fetchone())

    def test_discovery_continues_past_known_page_and_rejects_unparsed_page(self):
        self.add_title(1)
        job = self.create_job()
        self.assertFalse(self.discover(job, 1, self.listing_html(1))["done"])
        with self.assertRaisesRegex(ValueError, "no recognizable"):
            self.discover(job, 2, "<html>challenge</html>")
        self.assertEqual(len(self.discover(job, 2, self.listing_html(2))["tasks"]), 1)
        self.assertTrue(self.discover(job, 3, self.listing_html(2))["done"])
        with self.assertRaises(ValueError):
            animego_scans.complete_scan_job(self.db_path, job["job"]["id"], job["token"], {})

    def test_empty_listing_ends_discovery_but_challenge_does_not(self):
        job = self.create_job()
        self.discover(job, 1, self.listing_html(701))
        with self.assertRaisesRegex(ValueError, "no recognizable"):
            self.discover(job, 2, "<html>challenge</html>")
        self.assertTrue(self.discover(job, 2, '<div class="ani-list"></div>')["done"])

    def test_ready_metadata_is_preserved_by_automatic_import(self):
        con = scrape_animego.init_db(self.db_path)
        item = scrape_animego.parse_listing(self.listing_html(701))[0]
        detail = scrape_animego.parse_detail('<h1>Source title</h1>')
        scrape_animego.upsert_anime(con, item, detail, animego_scans.iso_timestamp(), authoritative_metadata=True)
        con.execute("update anime set editorial_status='ready', title='Edited title', description='Edited description' where id=701")
        scrape_animego.upsert_anime(con, item, detail, animego_scans.iso_timestamp(), authoritative_metadata=True)
        self.assertEqual(con.execute("select title, description, editorial_status from anime where id=701").fetchone(), ("Edited title", "Edited description", "ready"))
        con.close()

    def test_ready_release_facts_advance_without_erasing_editorial_work(self):
        con = scrape_animego.init_db(self.db_path)
        item = scrape_animego.parse_listing(self.listing_html(701))[0]
        detail = scrape_animego.parse_detail('<h1>Source title</h1>')
        detail['fields'] = {'Статус': 'Онгоинг', 'Эпизоды': '1 / 12'}
        scrape_animego.upsert_anime(con, item, detail, 'before', authoritative_metadata=True)
        con.execute("update anime set editorial_status='ready', title='Edited', description='Curated' where id=701")
        detail['fields'] = {'Статус': 'Вышел', 'Эпизоды': '12', 'Время': '24 мин.'}
        scrape_animego.upsert_anime(con, item, detail, 'after', authoritative_metadata=True)
        self.assertEqual(con.execute("select title,description,editorial_status,status,episodes_text,duration from anime where id=701").fetchone(), ('Edited', 'Curated', 'ready', 'Вышел', '12', '24 мин.'))
        self.assertEqual(json.loads(con.execute("select fields_json from anime where id=701").fetchone()[0])['Статус'], 'Вышел')
        detail['fields'] = {}
        scrape_animego.upsert_anime(con, item, detail, 'later', authoritative_metadata=True)
        self.assertEqual(con.execute("select status from anime where id=701").fetchone()[0], 'Вышел')
        con.close()

    def test_scan_refreshes_existing_title_without_new_episodes(self):
        self.add_title(701, playable=True)
        job = self.create_job()
        body = {'anime_id': 701, 'episodes': [], 'detail_html': '<h1>Source title</h1><div class="entity-field grid"><div class="text-body-tertiary">Статус</div><div class="text-break">Вышел</div></div>'}
        animego_scans.submit_scan_result(self.db_path, job['job']['id'], job['token'], body, server.PLAYER_HOSTS)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute('select status from anime where id=701').fetchone()[0], 'Вышел')
            self.assertEqual(con.execute('select count(*) from episodes where anime_id=701').fetchone()[0], 1)

    def test_metadata_failure_saves_episode_but_marks_scan_item_failed(self):
        self.add_title(701)
        job = self.create_job()
        body = self.result_payload(701, 70102)
        body["metadata_error"] = "Страница карточки недоступна"
        result = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], body, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertEqual(result["result"]["new_episode_count"], 1)
        self.assertEqual(result["job"]["error_count"], 1)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select status from animego_scan_job_items where job_id=? and anime_id=701", (job["job"]["id"],)).fetchone()[0], "failed")
            self.assertIsNotNone(con.execute("select 1 from episodes where id=70102").fetchone())

    def request(self, method, path, *, headers=None, body=None):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.AnimeHandler)
        httpd.db_path = str(self.db_path)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=10)
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            response_body = response.read()
            return response.status, dict(response.getheaders()), response_body
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def session_token(self):
        con = server.connect(self.db_path)
        try:
            token, _ = server.create_session(con, self.user["id"])
            con.commit()
            return token
        finally:
            con.close()

    def test_partial_selection_combines_current_personal_and_weighted_random(self):
        for anime_id in range(1, 21):
            self.add_title(anime_id)
        self.set_library_state(1, watch_status="watching")
        self.set_library_state(2, watch_status="watching")
        self.set_library_state(3, favorite=True)

        con = server.connect(self.db_path)
        try:
            selected = animego_scans.select_scan_items(
                con,
                "partial",
                self.user["id"],
                current_anime_id=1,
                rng=random.Random(17),
            )
        finally:
            con.close()

        reasons = [reason for _, reason in selected]
        selected_ids = {anime_id for anime_id, _ in selected}
        self.assertEqual(len(selected), 11)
        self.assertEqual(selected[0], (1, "current"))
        self.assertTrue({2, 3} <= selected_ids)
        self.assertEqual(reasons.count("personal"), 2)
        self.assertEqual(reasons.count("random"), 8)

    def test_partial_checks_entire_incomplete_library_even_recently_checked(self):
        now = animego_scans.now_utc()
        for anime_id in range(1, 25):
            self.add_title(anime_id, status="Онгоинг", episodes_text="1", playable=True)
            self.set_library_state(anime_id, favorite=anime_id <= 12,
                                   watch_status="watching" if anime_id >= 12 else "not_watching")
        self.add_title(25, status="Онгоинг", episodes_text="1", playable=True)
        self.add_title(26, status="Завершён", episodes_text="1", playable=True)
        self.set_library_state(26)  # A state timestamp alone is not a personal subscription.
        for anime_id in range(100, 112):
            self.add_title(anime_id)
        with closing(server.connect(self.db_path)) as con:
            for anime_id in range(1, 25):
                con.execute("insert into animego_title_scan_state(anime_id,next_eligible_at) values (?,?)",
                            (anime_id, animego_scans.iso_timestamp(now + dt.timedelta(days=7))))
            con.execute("insert into animego_title_scan_state(anime_id,last_checked_at) values (?,?)",
                        (25, animego_scans.iso_timestamp(now - dt.timedelta(hours=1))))
            con.commit()
            selected = animego_scans.select_scan_items(con, "partial", self.user["id"],
                                                       current_anime_id=25, rng=random.Random(7), now=now)
        self.assertEqual({i for i, reason in selected if reason == "personal"}, set(range(1, 25)))
        self.assertEqual(len(selected), 32)
        self.assertEqual(len({i for i, _ in selected}), 32)
        self.assertNotIn(25, dict(selected))
        self.assertNotIn(26, dict(selected))

    def test_open_nonpersonal_title_is_only_a_random_candidate(self):
        for anime_id in range(1, 12):
            self.add_title(anime_id)
        picker = Mock()
        picker.random.side_effect = [0.99] + [0.01] * 10
        with closing(server.connect(self.db_path)) as con:
            selected = dict(animego_scans.select_scan_items(
                con, "partial", self.user["id"], current_anime_id=1, rng=picker))
        self.assertEqual(len(selected), animego_scans.PARTIAL_EXTRA_LIMIT)
        self.assertNotIn(1, selected)
        self.assertEqual(set(selected.values()), {"random"})

    def test_twelve_hour_threshold_and_personal_exceptions_apply_to_both_modes(self):
        now = dt.datetime(2026, 11, 17, 12, tzinfo=dt.timezone.utc)
        for anime_id in range(1, 10):
            self.add_title(anime_id, status="Вышел" if anime_id == 6 else "Онгоинг")
        self.set_library_state(1, favorite=True)
        self.set_library_state(2, watch_status="watching")
        self.set_library_state(6, favorite=True)
        with closing(server.connect(self.db_path)) as con:
            for anime_id, hours in [(1, 1), (2, 1), (3, 1), (4, 12), (6, 1), (7, 13)]:
                con.execute(
                    "insert into animego_title_scan_state(anime_id,last_checked_at,next_eligible_at) values (?,?,?)",
                    (anime_id, animego_scans.iso_timestamp(now - dt.timedelta(hours=hours)),
                     animego_scans.iso_timestamp(now + dt.timedelta(days=7))),
                )
            con.execute("insert into animego_title_scan_state(anime_id,last_checked_at) values (8, 'invalid')")
            con.execute("insert into animego_title_scan_state(anime_id,last_checked_at) values (9, ?)",
                        (animego_scans.iso_timestamp(now + dt.timedelta(hours=1)),))
            con.commit()
            extended = dict(animego_scans.select_scan_items(con, "extended", self.user["id"], now=now))
            partial = dict(animego_scans.select_scan_items(
                con, "partial", self.user["id"], current_anime_id=3, now=now, rng=random.Random(1)))
            full = dict(animego_scans.select_scan_items(con, "full", self.user["id"], now=now))
        self.assertEqual(set(extended), {1, 2, 4, 5, 7, 8, 9})
        self.assertEqual(set(partial), {1, 2, 4, 5, 7, 8, 9})
        self.assertEqual(set(full), set(range(1, 10)))
        self.assertEqual(partial[1], "personal")
        self.assertEqual(partial[2], "personal")
        self.assertTrue(all(partial[i] == "random" for i in (4, 5, 7, 8, 9)))

    def test_title_recency_requires_all_linked_sources_to_be_recent(self):
        now = dt.datetime(2026, 11, 17, 12, tzinfo=dt.timezone.utc)
        mapping = {1: 1, 20_000_001: 1, 2: 2, 20_000_002: 2, 3: 3, 20_000_003: 3}
        for anime_id in mapping:
            self.add_title(anime_id, source="yummyanime" if anime_id >= 20_000_000 else "animego")
        with closing(server.connect(self.db_path)) as con:
            for anime_id, hours in [(1, 1), (20_000_001, 13), (2, 1),
                                    (20_000_002, 1), (3, 1)]:
                con.execute("insert into animego_title_scan_state(anime_id,last_checked_at) values (?,?)",
                            (anime_id, animego_scans.iso_timestamp(now - dt.timedelta(hours=hours))))
            con.commit()
            for mode in ("extended", "partial"):
                selected = dict(animego_scans.select_scan_items(
                    con, mode, self.user["id"], variant_map=mapping, now=now, rng=random.Random(1)))
                self.assertEqual(set(selected), {1, 20_000_001, 3, 20_000_003})
            self.set_library_state(2, favorite=True)
            selected = dict(animego_scans.select_scan_items(
                con, "extended", self.user["id"], variant_map=mapping, now=now))
            self.assertEqual(set(selected), set(mapping))

    def test_recency_uses_last_success_instead_of_last_failed_attempt(self):
        now = dt.datetime(2026, 11, 17, 12, tzinfo=dt.timezone.utc)
        self.add_title(1)
        self.add_title(2)

        def submit_at(anime_id, when, payload):
            job = self.create_job("full", now=when)
            animego_scans.submit_scan_result(
                self.db_path, job["job"]["id"], job["token"],
                {"anime_id": anime_id, **payload}, server.PLAYER_HOSTS, now=when)
            animego_scans.complete_scan_job(
                self.db_path, job["job"]["id"], job["token"], {"stopped": True}, now=when)

        submit_at(1, now - dt.timedelta(hours=13), {"episodes": []})
        submit_at(2, now - dt.timedelta(hours=1), {"episodes": []})
        for anime_id in (1, 2):
            submit_at(anime_id, now - dt.timedelta(minutes=1), {"error": "source unavailable"})
        with closing(server.connect(self.db_path)) as con:
            states = animego_scans.scan_state_by_anime_id(con, [1, 2])
            self.assertEqual(states[1]["last_checked_at"], animego_scans.iso_timestamp(now - dt.timedelta(minutes=1)))
            self.assertEqual(states[1]["last_successful_at"], animego_scans.iso_timestamp(now - dt.timedelta(hours=13)))
            for mode in ("partial", "extended"):
                selected = dict(animego_scans.select_scan_items(con, mode, self.user["id"], now=now))
                self.assertEqual(set(selected), {1})

    def test_failed_attempt_uses_latest_success_by_absolute_time(self):
        self.add_title(1)
        now = dt.datetime(2026, 11, 17, 22, 30, tzinfo=dt.timezone.utc)
        earlier = dt.datetime(2026, 11, 17, 12, tzinfo=dt.timezone(dt.timedelta(hours=2)))
        later = dt.datetime(2026, 11, 17, 11, tzinfo=dt.timezone.utc)
        for checked_at, payload in [(earlier, {"episodes": []}), (later, {"episodes": []}),
                                    (now - dt.timedelta(minutes=1), {"error": "unavailable"})]:
            job = self.create_job("full", now=checked_at)
            animego_scans.submit_scan_result(
                self.db_path, job["job"]["id"], job["token"],
                {"anime_id": 1, **payload}, server.PLAYER_HOSTS, now=checked_at)
            animego_scans.complete_scan_job(
                self.db_path, job["job"]["id"], job["token"], {"stopped": True}, now=checked_at)
        with closing(server.connect(self.db_path)) as con:
            state = animego_scans.scan_state_by_anime_id(con, [1])[1]
            self.assertEqual(state["last_successful_at"], animego_scans.iso_timestamp(later))
            self.assertNotIn(1, dict(animego_scans.select_scan_items(con, "extended", self.user["id"], now=now)))

    def test_partial_rotation_uses_shared_successful_checks_and_excludes_completed(self):
        for anime_id in range(1, 21):
            self.add_title(anime_id)
        self.add_title(21, status="Завершён", placeholder=True)
        self.add_title(30_000_022, source="kinogoo", status="Завершён")
        first = self.create_job("partial", rng=random.Random(1))
        first_ids = {task["anime_id"] for task in first["tasks"]}
        self.assertEqual(len(first_ids), 8)
        self.assertTrue(first_ids <= set(range(1, 21)))
        for anime_id in first_ids:
            animego_scans.submit_scan_result(self.db_path, first["job"]["id"], first["token"],
                                            {"anime_id": anime_id, "episodes": []}, server.PLAYER_HOSTS)
        animego_scans.complete_scan_job(self.db_path, first["job"]["id"], first["token"], {})
        with closing(server.connect(self.db_path)) as con:
            second = animego_scans.select_scan_items(con, "partial", self.user["id"] + 1,
                                                     rng=random.Random(1))
        self.assertEqual(len(second), 8)
        self.assertTrue(first_ids.isdisjoint(dict(second)))

    def test_weighted_selection_favors_old_successes_over_recent_checks(self):
        now = animego_scans.now_utc()
        for anime_id in range(1, 33):
            self.add_title(anime_id)
        with closing(server.connect(self.db_path)) as con:
            for anime_id in range(1, 33):
                age = 30 if anime_id <= 16 else 1
                con.execute("insert into animego_title_scan_state(anime_id,last_checked_at) values (?,?)",
                            (anime_id, animego_scans.iso_timestamp(now - dt.timedelta(days=age))))
            con.commit()
            old_count = sum(i <= 16 for seed in range(100) for i, _ in
                            animego_scans.select_scan_items(con, "partial", self.user["id"],
                                                          now=now, rng=random.Random(seed)))
        self.assertGreater(old_count, 640)  # >80% from the older half, not uniform selection.

    def test_recent_content_changes_raise_weight_without_erasing_age_priority(self):
        now = animego_scans.now_utc()
        def state(days):
            return {"last_successful_at": animego_scans.iso_timestamp(now - dt.timedelta(days=days))}
        plain = {"last_content_change_at": None}
        updated = {"last_content_change_at": animego_scans.iso_timestamp(now)}
        self.assertGreater(animego_scans.partial_scan_weight(updated, state(5), now),
                           animego_scans.partial_scan_weight(plain, state(5), now))
        self.assertGreater(animego_scans.partial_scan_weight(plain, state(30), now),
                           animego_scans.partial_scan_weight(updated, state(1), now))

    def test_rotation_reads_content_events_but_not_new_card_or_metadata_timestamps(self):
        self.add_title(1)
        self.add_title(2)
        changed = animego_scans.iso_timestamp()
        with closing(server.connect(self.db_path)) as con:
            for anime_id, event in [(1, "new_episode"), (2, "new_title")]:
                con.execute("insert into content_update_events(event_type,anime_id,occurred_at,dedupe_key) values (?,?,?,?)",
                            (event, anime_id, changed, f"fixture-{anime_id}"))
            rows = {row["id"]: row for row in animego_scans.scan_candidate_rows(con)}
        self.assertEqual(rows[1]["last_content_change_at"], changed)
        self.assertIsNone(rows[2]["last_content_change_at"])

    def test_failed_attempt_does_not_become_successful_check(self):
        self.add_title(1)
        first = self.create_job("partial")
        animego_scans.submit_scan_result(self.db_path, first["job"]["id"], first["token"],
                                        {"anime_id": 1, "episodes": []}, server.PLAYER_HOSTS)
        animego_scans.complete_scan_job(self.db_path, first["job"]["id"], first["token"], {})
        with closing(server.connect(self.db_path)) as con:
            success = animego_scans.scan_state_by_anime_id(con, [1])[1]["last_successful_at"]
        later = animego_scans.now_utc() + dt.timedelta(days=2)
        second = self.create_job("partial", now=later)
        animego_scans.submit_scan_result(self.db_path, second["job"]["id"], second["token"],
                                        {"anime_id": 1, "error": "network failure"}, server.PLAYER_HOSTS, now=later)
        with closing(server.connect(self.db_path)) as con:
            state = animego_scans.scan_state_by_anime_id(con, [1])[1]
        self.assertEqual(state["last_successful_at"], success)
        self.assertFalse(animego_scans.timestamp_is_due(state["next_eligible_at"], later))

    def test_personal_variant_maps_to_animego_source(self):
        self.add_title(10, title="Canonical scanner title")
        self.add_title(
            10_000_010,
            title="Canonical scanner title",
            source="yummyanime",
            status="Завершён",
            episodes_text="1",
        )
        self.set_library_state(10_000_010, watch_status="watching")
        con = server.connect(self.db_path)
        try:
            selected = animego_scans.select_scan_items(
                con,
                "partial",
                self.user["id"],
                variant_map={10_000_010: 10},
                rng=random.Random(1),
            )
        finally:
            con.close()
        self.assertIn((10, "personal"), selected)

    def test_full_selection_includes_completed_and_rechecks_known_players(self):
        self.add_title(1, playable=True)
        self.add_title(2, status="Завершён", placeholder=True)
        self.add_title(3, status="Завершён", episodes_text="1", playable=True)
        con = server.connect(self.db_path)
        try:
            selected = animego_scans.select_scan_items(
                con, "full", self.user["id"]
            )
        finally:
            con.close()
        self.assertEqual({anime_id for anime_id, _ in selected}, {1, 2, 3})
        self.assertTrue(all(reason == "full" for _, reason in selected))
        with closing(server.connect(self.db_path)) as con:
            self.assertTrue(all(not task["known_episode_ids"] for task in animego_scans.task_payloads(con, selected)))

    def test_full_and_extended_include_unknown_age_without_observation(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        self.add_title(1)
        self.add_title(2)
        self.add_title(3, source="kinogoo")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity")
            con.execute("insert into animego_title_scan_state(anime_id,last_changed_at) values (?,?)", (1, "2026-11-14T12:00:00+00:00"))
            con.execute("insert into animego_title_scan_state(anime_id,last_changed_at) values (?,?)", (2, "2025-01-01T00:00:00+00:00"))
            con.commit()
            extended = animego_scans.select_scan_items(con, "extended", self.user["id"], now=now)
            full = animego_scans.select_scan_items(con, "full", self.user["id"], now=now)
        self.assertEqual({anime_id for anime_id, _ in extended}, {1, 2, 3})
        self.assertEqual({anime_id for anime_id, _ in full}, {1, 2, 3})
        job = self.create_job("extended", now=now)
        self.assertEqual(job["job"]["mode"], "extended")
        self.assertTrue(job["discovery"])

    def test_monthly_observations_drive_extended_without_hiding_personal_or_full(self):
        start = animego_scans.now_utc() + dt.timedelta(days=1)
        self.add_title(1, status="Онгоинг", playable=True)
        self.set_library_state(1, favorite=True)
        body = self.result_payload(1, 101)
        body.update(full_content_checked=True, detail_html="<h1>Source title</h1>")

        def check(at, payload, mode="partial"):
            job = self.create_job(mode, now=at)
            animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], payload,
                                             server.PLAYER_HOSTS, now=at)
            animego_scans.complete_scan_job(self.db_path, job["job"]["id"], job["token"], {"stopped": mode == "full"}, now=at)

        def selected(mode, at):
            with closing(server.connect(self.db_path)) as con:
                return dict(animego_scans.select_scan_items(con, mode, self.user["id"], now=at))

        check(start, body)
        self.assertIn(1, selected("extended", start + dt.timedelta(days=28)))
        end = scan_observations.one_month_after(start)
        self.assertIn(1, selected("extended", end))  # Time passing alone is not a second check.
        check(end, body)
        self.assertNotIn(1, selected("extended", end))
        self.assertNotIn(1, selected("partial", end))
        self.assertIn(1, selected("full", end))

        changed = self.result_payload(1, 101, provider=self.provider(provider_id="another-provider"))
        changed.update(full_content_checked=True, detail_html="<h1>Source title</h1>")
        check(end + dt.timedelta(days=1), changed, mode="full")
        self.assertIn(1, selected("extended", end + dt.timedelta(days=1)))
        with closing(server.connect(self.db_path)) as con:
            obs = con.execute("select * from scan_source_observations where anime_id=1").fetchone()
            self.assertEqual(obs["unchanged_since"], animego_scans.iso_timestamp(end + dt.timedelta(days=1)))

    def test_incomplete_failed_or_legacy_results_do_not_certify_inactivity(self):
        start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        self.add_title(1)
        self.set_library_state(1, favorite=True)
        body = self.result_payload(1, 101)
        body.update(full_content_checked=True, detail_html="<h1>Source title</h1>")
        job = self.create_job("partial", now=start)
        animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], body,
                                         server.PLAYER_HOSTS, now=start)
        animego_scans.complete_scan_job(self.db_path, job["job"]["id"], job["token"], {}, now=start)
        later = start + dt.timedelta(days=32)
        job = self.create_job("partial", now=later)
        body["full_content_checked"] = False
        animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], body,
                                         server.PLAYER_HOSTS, now=later)
        animego_scans.complete_scan_job(self.db_path, job["job"]["id"], job["token"], {}, now=later)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select last_attempt_complete from scan_source_observations where anime_id=1").fetchone()[0], 0)
            self.assertIn(1, dict(animego_scans.select_scan_items(con, "extended", self.user["id"], now=later)))

    def test_conflicting_status_and_unknown_linked_source_remain_eligible(self):
        self.add_title(1, status="Вышел")
        self.add_title(20_000_001, source="yummyanime", status="Онгоинг")
        with closing(server.connect(self.db_path)) as con:
            ids = dict(animego_scans.select_scan_items(con, "extended", self.user["id"],
                                                       variant_map={1: 1, 20_000_001: 1}))
            self.assertEqual(set(ids), {1, 20_000_001})
            tasks = animego_scans.task_payloads(con, [(1, "personal")])
            self.assertEqual(tasks[0]["known_episode_ids"], [])

    def test_inactive_group_requires_all_sources_and_reactivates_after_background_change(self):
        start = animego_scans.now_utc() + dt.timedelta(days=1)
        end = scan_observations.one_month_after(start)
        self.add_title(1)
        self.add_title(20_000_001, source="yummyanime")
        mapping = {1: 1, 20_000_001: 1}
        snapshots = self.result_payload(1, 101)["episodes"]
        with closing(server.connect(self.db_path)) as con:
            rows = {row["id"]: row for row in animego_scans.scan_candidate_rows(con, include_completed=True, include_all_sources=True)}
            for anime_id in (1, 20_000_001):
                scan_observations.record(con, rows[anime_id], snapshots, start, complete=True)
            scan_observations.record(con, rows[1], snapshots, end, complete=True)
            selected = animego_scans.select_scan_items(con, "extended", self.user["id"], variant_map=mapping, now=end)
            self.assertEqual({item[0] for item in selected}, {1, 20_000_001})
            scan_observations.record(con, rows[20_000_001], snapshots, end, complete=True)
            self.assertEqual(animego_scans.select_scan_items(con, "extended", self.user["id"], variant_map=mapping, now=end), [])
            con.execute("insert into content_update_events(event_type,anime_id,occurred_at,dedupe_key) values ('new_provider',1,?,?)",
                        (animego_scans.iso_timestamp(start - dt.timedelta(days=1)), "background-change"))
            selected = animego_scans.select_scan_items(con, "extended", self.user["id"], variant_map=mapping, now=end + dt.timedelta(days=1))
            self.assertEqual({item[0] for item in selected}, {1, 20_000_001})

    def test_legacy_job_cannot_create_observation(self):
        self.add_title(1)
        self.set_library_state(1, favorite=True)
        job = self.create_job("partial")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from scan_observation_jobs where job_id=?", (job["job"]["id"],))
            con.commit()
        body = self.result_payload(1, 101)
        body.update(full_content_checked=True, detail_html="<h1>Source title</h1>")
        animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], body, server.PLAYER_HOSTS)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select count(*) from scan_source_observations").fetchone()[0], 0)

    def test_delayed_result_is_not_a_month_old_observation(self):
        start = animego_scans.now_utc() + dt.timedelta(days=1)
        end = scan_observations.one_month_after(start)
        self.add_title(1)
        snapshots = self.result_payload(1, 101)["episodes"]
        with closing(server.connect(self.db_path)) as con:
            row = animego_scans.scan_candidate_rows(con, include_completed=True, include_all_sources=True)[0]
            scan_observations.record(con, row, snapshots, start, complete=True)
            scan_observations.record(con, row, snapshots, end + dt.timedelta(hours=1), complete=True,
                                     started_at=end - dt.timedelta(hours=1))
            selected = animego_scans.select_scan_items(con, "extended", self.user["id"], now=end + dt.timedelta(hours=1))
            self.assertIn(1, dict(selected))
            scan_observations.record(con, row, snapshots, end + dt.timedelta(hours=2), complete=True,
                                     started_at=end + dt.timedelta(hours=2))
            self.assertNotIn(1, dict(animego_scans.select_scan_items(con, "extended", self.user["id"], now=end + dt.timedelta(hours=2))))

    def test_claimed_complete_result_omitting_known_playable_episode_is_not_evidence(self):
        self.add_title(1, playable=True)
        self.set_library_state(1, favorite=True)
        job = self.create_job("partial")
        body = self.result_payload(1, 102)
        body.update(full_content_checked=True, detail_html="<h1>Source title</h1>")
        animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], body, server.PLAYER_HOSTS)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select count(*) from scan_source_observations").fetchone()[0], 0)

    def test_player_token_rotation_does_not_reset_fingerprint(self):
        first = self.result_payload(1, 101)["episodes"]
        second = self.result_payload(1, 101)["episodes"]
        provider = second[0]["providers"][0]
        provider["embed_url"] = provider["embed_url"].replace("new-secret-token", "rotated-token")
        provider["embed_url_redacted"] = scrape_animego.redact_embed_url(provider["embed_url"])
        self.assertEqual(scan_observations.fingerprint(first), scan_observations.fingerprint(second))
        provider["embed_url"] = provider["embed_url"].replace("serial/500/", "serial/501/")
        provider["embed_url_redacted"] = scrape_animego.redact_embed_url(provider["embed_url"])
        self.assertNotEqual(scan_observations.fingerprint(first), scan_observations.fingerprint(second))
        provider["embed_url"] = provider["embed_url"].replace("serial/501/", "serial/500/")
        provider["embed_url_redacted"] = scrape_animego.redact_embed_url(provider["embed_url"])
        provider["translation_id"] += 1
        self.assertNotEqual(scan_observations.fingerprint(first), scan_observations.fingerprint(second))

    def test_youtube_fingerprint_tracks_video_id_without_tracking_query(self):
        first = self.result_payload(1, 101)["episodes"]
        second = self.result_payload(1, 101)["episodes"]
        for snapshots in (first, second):
            provider = snapshots[0]["providers"][0]
            provider.update(embed_host="www.youtube.com", embed_url="https://www.youtube.com/embed/R29CU0dg0ts?token=one",
                            embed_url_redacted="//www.youtube.com/embed/<redacted>?<redacted>")
        second[0]["providers"][0]["embed_url"] = "https://www.youtube.com/embed/R29CU0dg0ts?token=two"
        self.assertEqual(scan_observations.fingerprint(first), scan_observations.fingerprint(second))
        second[0]["providers"][0]["embed_url"] = "https://www.youtube.com/embed/abcdefghijk?token=two"
        self.assertNotEqual(scan_observations.fingerprint(first), scan_observations.fingerprint(second))
        for snapshots in (first, second):
            provider = snapshots[0]["providers"][0]
            provider["embed_host"] = "www.youtube.com:443"
            provider["embed_url"] = provider["embed_url"].replace("www.youtube.com/", "www.youtube.com:443/")
        self.assertNotEqual(scan_observations.fingerprint(first), scan_observations.fingerprint(second))

    def test_vkvideo_fingerprint_tracks_video_identity_without_access_hash(self):
        first = self.result_payload(1, 101)["episodes"]
        second = self.result_payload(1, 101)["episodes"]
        for snapshots in (first, second):
            snapshots[0]["providers"][0].update(
                embed_host="vkvideo.ru", embed_url="https://vkvideo.ru/video_ext.php?oid=-123&id=456&hash=one",
                embed_url_redacted="//vkvideo.ru/<redacted>.php?<redacted>",
            )
        second[0]["providers"][0]["embed_url"] = "https://vkvideo.ru/video_ext.php?hash=two&id=456&oid=-123"
        self.assertEqual(scan_observations.fingerprint(first), scan_observations.fingerprint(second))
        second[0]["providers"][0]["embed_url"] = "https://vkvideo.ru/video_ext.php?oid=-123&id=457&hash=two"
        self.assertNotEqual(scan_observations.fingerprint(first), scan_observations.fingerprint(second))

    def test_changed_player_address_resets_monthly_observation(self):
        start = animego_scans.now_utc() + dt.timedelta(days=1)
        end = scan_observations.one_month_after(start)
        self.add_title(1, status="Онгоинг")
        first = self.result_payload(1, 101)["episodes"]
        second = self.result_payload(1, 101)["episodes"]
        provider = second[0]["providers"][0]
        provider["embed_url"] = provider["embed_url"].replace("serial/500/", "serial/501/")
        provider["embed_url_redacted"] = scrape_animego.redact_embed_url(provider["embed_url"])
        with closing(server.connect(self.db_path)) as con:
            row = animego_scans.scan_candidate_rows(con, include_completed=True, include_all_sources=True)[0]
            scan_observations.record(con, row, first, start, complete=True)
            scan_observations.record(con, row, second, end, complete=True)
            observation = con.execute("select * from scan_source_observations where anime_id=1").fetchone()
            self.assertEqual(observation["unchanged_since"], animego_scans.iso_timestamp(end))
            self.assertFalse(scan_observations.completed_group([row], {1: observation}, end))

    def test_legacy_fingerprint_cannot_prove_player_unchanged(self):
        start = animego_scans.now_utc() + dt.timedelta(days=1)
        end = scan_observations.one_month_after(start)
        self.add_title(1, status="Онгоинг")
        snapshots = self.result_payload(1, 101)["episodes"]
        with closing(server.connect(self.db_path)) as con:
            row = animego_scans.scan_candidate_rows(con, include_completed=True, include_all_sources=True)[0]
            scan_observations.record(con, row, snapshots, start, complete=True)
            scan_observations.record(con, row, snapshots, end, complete=True)
            con.execute("update scan_source_observations set content_fingerprint=? where anime_id=1", ("0" * 64,))
            legacy = con.execute("select * from scan_source_observations where anime_id=1").fetchone()
            self.assertFalse(scan_observations.completed_group([row], {1: legacy}, end))
            scan_observations.record(con, row, snapshots, end + dt.timedelta(hours=1), complete=True)
            fresh = con.execute("select * from scan_source_observations where anime_id=1").fetchone()
            self.assertEqual(fresh["unchanged_since"], animego_scans.iso_timestamp(end + dt.timedelta(hours=1)))

    def test_released_status_is_recognized_as_completed(self):
        self.add_title(1, status="released")
        self.set_library_state(1, favorite=True)
        with closing(server.connect(self.db_path)) as con:
            for mode in ("partial", "extended"):
                self.assertNotIn(1, dict(animego_scans.select_scan_items(con, mode, self.user["id"])))

    def test_partial_skips_favorite_completed_long_ago(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        self.add_title(1, status="Вышел")
        self.set_library_state(1, favorite=True)
        with closing(server.connect(self.db_path)) as con:
            con.execute("insert into anime_fields(anime_id,label,value) values (1, 'Выпуск', '2020')")
            con.commit()
            selected = animego_scans.select_scan_items(con, "partial", self.user["id"], now=now)
        self.assertNotIn(1, dict(selected))

    def test_partial_skips_completed_personal_groups_but_keeps_unknown_and_conflicting(self):
        self.add_title(1, status="Вышел")
        self.set_library_state(1, favorite=True)
        self.add_title(2, status="Завершён")
        self.set_library_state(2, watch_status="watching")
        self.add_title(3, status="")
        self.set_library_state(3, favorite=True)
        self.add_title(4, status="Вышел")
        self.add_title(20_000_004, source="yummyanime", status="Онгоинг")
        self.set_library_state(4, favorite=True)
        mapping = {4: 4, 20_000_004: 4}
        with closing(server.connect(self.db_path)) as con:
            partial = dict(animego_scans.select_scan_items(con, "partial", self.user["id"],
                                                            current_anime_id=1, variant_map=mapping))
            full = dict(animego_scans.select_scan_items(con, "full", self.user["id"], variant_map=mapping))
        self.assertEqual(set(partial), {3, 4, 20_000_004})
        self.assertEqual(set(full), {1, 2, 3, 4, 20_000_004})

    def test_full_queues_every_source_even_without_activity(self):
        ids = [(1, "animego"), (30_000_001, "kinogoo"), (10_000_001, "yummyanime"),
               (20_000_001, "yummyanime"), (50_000_001, "kinogo")]
        for anime_id, source in ids:
            self.add_title(anime_id, source=source)
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity")
            con.commit()
            selected = animego_scans.select_scan_items(con, "full", self.user["id"])
            tasks = animego_scans.task_payloads(con, selected)
        self.assertEqual({task["anime_id"] for task in tasks}, {anime_id for anime_id, _ in ids})
        self.assertEqual({task["source"] for task in tasks}, {source for _, source in ids})

    def test_partial_personal_title_checks_every_linked_source(self):
        for anime_id, source in [(1, "animego"), (10_000_001, "yummyanime"), (20_000_001, "yummyanime")]:
            self.add_title(anime_id, source=source)
        self.set_library_state(1, favorite=True)
        mapping = {1: 1, 10_000_001: 1, 20_000_001: 1}
        with closing(server.connect(self.db_path)) as con:
            selected = animego_scans.select_scan_items(con, "partial", self.user["id"], variant_map=mapping)
        self.assertEqual({anime_id for anime_id, _ in selected}, set(mapping))
        self.assertTrue(all(reason == "personal" for _, reason in selected))

    def test_full_yummy_source_saves_episodes_and_release_status_idempotently(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime", status="Онгоинг")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1',editorial_status='ready' where id=?", (page, anime_id))
            con.commit()
        data = {
            "anime_id": 1, "anime_url": "fixture", "title": "Fixture", "episodes": {"count": 1},
            "anime_status": {"title": "Вышел"}, "videos": [{"number": 1, "video_id": 99,
            "iframe_url": "https://kodikplayer.com/serial/99/secret/720p", "data": {"player": "Kodik", "dubbing": "Voice"}}],
        }
        job = self.create_job("full")
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")) as fetch:
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
            replay = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result["result"]["new_episode_count"], 1)
        self.assertEqual(replay["result"]["status"], "already_processed")
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select status from anime where id=?", (anime_id,)).fetchone()[0], "Вышел")
            self.assertEqual(con.execute("select count(*) from episodes where anime_id=?", (anime_id,)).fetchone()[0], 1)
            self.assertEqual(con.execute("select user_id from animego_episode_additions where anime_id=?", (anime_id,)).fetchone()[0], self.user["id"])

    def test_modern_source_accepts_many_raw_videos_when_validated_players_fit_the_limit(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1' where id=?", (page, anime_id))
            con.commit()
        ignored = {"number": 1, "iframe_url": "", "data": {"player": "Alloha"}}
        playable = {"number": 1, "video_id": 99, "iframe_url": "https://kodikplayer.com/serial/99/secret/720p",
                    "data": {"player": "Kodik", "dubbing": "Voice"}}
        data = {"anime_id": 1, "anime_url": "fixture", "title": "Fixture", "episodes": {"count": 1},
                "videos": [ignored] * 5885 + [playable]}
        job = self.create_job("full")
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")):
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "completed")
        self.assertEqual(result["result"]["new_episode_count"], 1)
        self.assertEqual(result["result"]["new_provider_count"], 1)

    def test_modern_source_accepts_more_than_5000_validated_players(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1' where id=?", (page, anime_id))
            con.commit()
        videos = [{"number": index // 90 + 1, "video_id": index + 1,
                   "iframe_url": f"https://kodikplayer.com/serial/{index + 1}/secret/720p",
                   "data": {"player": "Kodik", "dubbing": "Voice"}} for index in range(5101)]
        data = {"anime_id": 1, "anime_url": "fixture", "title": "Fixture",
                "episodes": {"count": 57}, "videos": videos}
        now = dt.datetime(2026, 11, 22, 12, tzinfo=dt.timezone.utc)
        job = self.create_job("full", now=now)
        replay_at = now + dt.timedelta(seconds=1)
        args = (self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")) as fetch:
            result = animego_scans.resolve_assigned_source(*args, now=now)
            replay = animego_scans.resolve_assigned_source(*args, now=replay_at)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result["result"]["status"], "completed")
        self.assertEqual(result["result"]["new_episode_count"], 57)
        self.assertEqual(result["result"]["new_provider_count"], 5101)
        self.assertEqual(replay["result"]["status"], "already_processed")
        self.assertEqual(replay["job"]["checked_items"], result["job"]["checked_items"])
        self.assertEqual(dt.datetime.fromisoformat(replay["job"]["expires_at"]), replay_at + dt.timedelta(hours=24))

    def test_modern_source_still_rejects_excessive_validated_players(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1' where id=?", (page, anime_id))
            con.commit()
        videos = [{"number": 1, "video_id": index,
                   "iframe_url": f"https://kodikplayer.com/serial/{index}/secret/720p",
                   "data": {"player": "Kodik"}} for index in range(1, 4)]
        data = {"anime_id": 1, "anime_url": "fixture", "title": "Fixture", "episodes": {"count": 1}, "videos": videos}
        job = self.create_job("full")
        with patch.object(animego_scans, "MAX_SOURCE_PROVIDERS", 2), patch.object(
            animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")
        ):
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select count(*) from episodes where anime_id=?", (anime_id,)).fetchone()[0], 0)

    def test_yummy_discovery_accepts_more_than_5000_validated_players(self):
        job = self.create_job("full")
        listing = {"response": [{"anime_id": 1, "anime_url": "fixture", "title": "Fixture"}]}
        with patch.object(animego_scans.yummy, "fetch_json", return_value=listing):
            found = animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 1)
        self.assertEqual([task["anime_id"] for task in found["tasks"]], [20_000_001])
        videos = [{"number": index // 90 + 1, "video_id": index + 1,
                   "iframe_url": f"https://kodikplayer.com/serial/{index + 1}/secret/720p",
                   "data": {"player": "Kodik", "dubbing": "Voice"}} for index in range(5001)]
        data = {"anime_id": 1, "anime_url": "fixture", "title": "Fixture",
                "episodes": {"count": 56}, "videos": videos}
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")):
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], 20_000_001, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "completed")
        self.assertEqual(result["result"]["new_episode_count"], 56)
        self.assertEqual(result["result"]["new_provider_count"], 5001)

    def test_modern_source_still_rejects_excessive_raw_videos(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1' where id=?", (page, anime_id))
            con.commit()
        data = {"anime_id": 1, "episodes": {"count": 1}, "videos": [{}] * (animego_scans.MAX_SOURCE_VIDEOS + 1)}
        job = self.create_job("full")
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")):
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertEqual(result["job"]["error_count"], 1)

    def test_result_provider_limit_remains_in_force(self):
        providers = [self.provider(provider_id=f"provider-{index}") for index in range(100)]
        episodes = [{"episode": {"id": index + 1, "number": str(index + 1)}, "providers": providers}
                    for index in range(51)]
        with self.assertRaisesRegex(ValueError, "too many providers in result"):
            animego_scans.validate_result_payload({"anime_id": 1, "episodes": episodes}, 1, server.PLAYER_HOSTS)

    def test_youtube_player_accepts_only_canonical_video_embeds(self):
        provider = self.provider()
        provider["embed_url"] = "https://www.youtube.com/embed/R29CU0dg0ts?start=10"
        accepted = animego_scans.validated_provider(provider, server.PLAYER_HOSTS)
        self.assertEqual(accepted["embed_host"], "www.youtube.com")
        explicit_port = {**provider, "embed_url": "https://www.youtube.com:443/embed/R29CU0dg0ts"}
        self.assertEqual(animego_scans.validated_provider(explicit_port, server.PLAYER_HOSTS)["embed_host"], "www.youtube.com")
        for url in (
            "https://www.youtube.com/watch?v=R29CU0dg0ts",
            "https://www.youtube.com/embed/too-short",
            "https://www.youtube.com/embed/R29CU0dg0ts/extra",
            "https://sub.www.youtube.com/embed/R29CU0dg0ts",
            "https://www.youtube.com:444/embed/R29CU0dg0ts",
            "https://user@www.youtube.com/embed/R29CU0dg0ts",
            "http://www.youtube.com/embed/R29CU0dg0ts",
        ):
            with self.subTest(url=url):
                self.assertIsNone(animego_scans.validated_provider({**provider, "embed_url": url}, server.PLAYER_HOSTS))

    def test_vkvideo_accepts_only_video_embeds_with_unambiguous_ids(self):
        provider = self.provider()
        provider["embed_url"] = "\u2009//vkvideo.ru/video_ext.php?oid=-123&id=456&hash=token"
        accepted = animego_scans.validated_provider(provider, server.PLAYER_HOSTS)
        self.assertEqual(accepted["embed_host"], "vkvideo.ru")
        self.assertEqual(accepted["embed_url"], "//vkvideo.ru/video_ext.php?oid=-123&id=456&hash=token")
        explicit_port = {**provider, "embed_url": "https://vkvideo.ru:443/video_ext.php?oid=-123&id=456"}
        self.assertEqual(animego_scans.validated_provider(explicit_port, server.PLAYER_HOSTS)["embed_host"], "vkvideo.ru")
        for url in (
            "https://vkvideo.ru/video_ext.php?oid=-123",
            "https://vkvideo.ru/video_ext.php?oid=-123&id=456&id=789",
            "https://vkvideo.ru/video_ext.php?oid=abc&id=456",
            "https://vkvideo.ru/other?oid=-123&id=456",
            "https://sub.vkvideo.ru/video_ext.php?oid=-123&id=456",
            "https://vkvideo.ru:444/video_ext.php?oid=-123&id=456",
            "https://user@vkvideo.ru/video_ext.php?oid=-123&id=456",
            "http://vkvideo.ru/video_ext.php?oid=-123&id=456",
        ):
            with self.subTest(url=url):
                self.assertIsNone(animego_scans.validated_provider({**provider, "embed_url": url}, server.PLAYER_HOSTS))

    def test_modern_source_saves_vkvideo_embed_as_a_playable_provider(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1' where id=?", (page, anime_id))
            con.commit()
        data = {"anime_id": 1, "anime_url": "fixture", "title": "Fixture", "episodes": {"count": 1},
                "videos": [{"number": 1, "video_id": 99, "iframe_url": "\u2009//vkvideo.ru/video_ext.php?oid=-123&id=456",
                            "data": {"player": "Плеер VK", "dubbing": "Субтитры"}}]}
        job = self.create_job("full")
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")):
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "completed")
        self.assertEqual(result["result"]["new_provider_count"], 1)
        with closing(server.connect(self.db_path)) as con:
            row = con.execute("select provider_title,embed_host from video_sources where anime_id=?", (anime_id,)).fetchone()
        self.assertEqual(tuple(row), ("VK", "vkvideo.ru"))

    def test_modern_source_saves_youtube_embed_as_a_playable_provider(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1' where id=?", (page, anime_id))
            con.commit()
        data = {"anime_id": 1, "anime_url": "fixture", "title": "Fixture", "episodes": {"count": 1},
                "videos": [{"number": 1, "video_id": 99, "iframe_url": "https://www.youtube.com/embed/R29CU0dg0ts",
                            "data": {"player": "Плеер YouTube", "dubbing": "Субтитры"}}]}
        job = self.create_job("full")
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")):
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "completed")
        self.assertEqual(result["result"]["new_provider_count"], 1)
        with closing(server.connect(self.db_path)) as con:
            row = con.execute("select provider_title,embed_host from video_sources where anime_id=?", (anime_id,)).fetchone()
        self.assertEqual(tuple(row), ("YouTube", "www.youtube.com"))

    def test_legacy_player_parameters_remain_compatible(self):
        soup = animego_scans.yummy.BeautifulSoup('<div class="xfplayer" data-params="mod=kodik-player&amp;id=1"></div>', "lxml")
        player = animego_scans.yummy.parse_player_params(soup, expected_source_id=1)[0]
        self.assertEqual(player["provider_id"], "yummy-kodik-player")
        fetch = Mock(return_value=json.dumps({"success": True, "data": "https://kodikplayer.com/serial/42/secret"}))
        url = animego_scans.yummy.fetch_player_url(player, "https://yummyanime.tv/1-fixture.html", fetcher=fetch)
        self.assertEqual(url, "https://kodikplayer.com/serial/42/secret")
        self.assertEqual(fetch.call_args.args[0], "/engine/ajax/controller.php?mod=kodik-player&id=1")

    def test_legacy_relay_imports_kodik_and_reports_unsupported_or_missing_episodes(self):
        anime_id = 10_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://yummyanime.tv/1-fixture.html"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='1' where id=?", (page, anime_id))
            con.commit()
        page_html = '''<h1>Fixture</h1><div class="inner-page__img"><span class="movie-item__label">3 серии</span></div>
            <div data-player-anime-id="1"><div data-player-slot="0" data-player-title="Плеер Alloha"></div>
            <div data-player-slot="1" data-player-title="Плеер Kodik"></div></div>'''
        player_html = '''<div class="serial-seasons-box"><select><option selected value="1" data-serial-id="42" data-serial-hash="secret">1</option></select></div>
            <div class="serial-series-box"><select><option value="1">1</option><option value="2">2</option></select></div>'''
        def fetch(url, **_kwargs):
            if url == page:
                return page_html
            if url == "/engine/ajax/controller.php?mod=player&id=1&slot=1":
                return json.dumps({"status": True, "data": {"name": "Kodik", "kind": "iframe", "src": "https://kodikplayer.com/serial/42/secret/720p"}})
            if url.startswith("https://kodikplayer.com/serial/"):
                return player_html
            self.fail(f"unexpected upstream request: {url}")
        job = self.create_job("full")
        with patch.object(animego_scans.yummy, "fetch_text", side_effect=fetch):
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertEqual(result["result"]["new_episode_count"], 2)
        self.assertIn("Не все серии", result["result"]["error"])
        self.assertIn("2 из 3 серий", result["result"]["error"])
        self.assertIn("не поддерживаются", result["result"]["error"])
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select count(*) from episodes where anime_id=?", (anime_id,)).fetchone()[0], 2)

    def test_legacy_relay_rejects_a_different_source_identity(self):
        anime_id = 10_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://yummyanime.tv/1-fixture.html"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='1' where id=?", (page, anime_id))
            con.commit()
        html = '<h1>Fixture</h1><div data-player-anime-id="2"><div data-player-slot="0" data-player-title="Плеер Kodik"></div></div>'
        job = self.create_job("full")
        with patch.object(animego_scans.yummy, "fetch_text", return_value=html) as fetch:
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertEqual(fetch.call_count, 1)

    def test_full_yummy_source_authenticates_before_fetch_and_records_unavailable(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1' where id=?", (page, anime_id))
            con.commit()
        data = {
            "anime_id": 1, "anime_url": "fixture", "title": "Fixture", "episodes": {"count": 1},
            "anime_status": {"title": "Вышел"}, "videos": [],
        }
        job = self.create_job("full")
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/fixture")) as fetch:
            with self.assertRaises(animego_scans.ScanAuthenticationError):
                animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], "wrong", anime_id, server.PLAYER_HOSTS)
            self.assertEqual(fetch.call_count, 0)
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertEqual(result["job"]["error_count"], 1)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select status from anime where id=?", (anime_id,)).fetchone()[0], "Вышел")

    def test_full_discovers_yummy_titles_and_only_imports_playable_cards(self):
        self.add_title(20_000_001, source="yummyanime")
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set source_id='yummyani:1' where id=20000001")
            con.commit()
        start = animego_scans.now_utc().replace(microsecond=0)
        job = self.create_job("full", now=start)
        listing = {"response": [
            {"anime_id": 1, "anime_url": "known", "title": "Known"},
            {"anime_id": 2, "anime_url": "new-title", "title": "New"},
        ]}
        with patch.object(animego_scans.yummy, "fetch_json", return_value=listing) as fetch:
            with self.assertRaises(animego_scans.ScanAuthenticationError):
                animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], "wrong", 1)
            fetch.assert_not_called()
            found = animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 1,
                                                        now=start + dt.timedelta(seconds=1))
            replay = animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 1,
                                                         now=start + dt.timedelta(seconds=2))
        self.assertTrue(found["done"])
        self.assertEqual([task["anime_id"] for task in found["tasks"]], [20_000_002])
        self.assertEqual(replay, found)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select expires_at from animego_scan_jobs where id=?", (job["job"]["id"],)).fetchone()[0],
                             replay["job"]["expires_at"])
        data = {"anime_id": 2, "anime_url": "new-title", "title": "New", "episodes": {"count": 1},
                "anime_status": {"title": "Вышел"}, "videos": [{"number": 1, "video_id": 2,
                "iframe_url": "https://kodikplayer.com/serial/2/secret/720p", "data": {"player": "Kodik"}}]}
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=(data, "https://api.yani.tv/anime/new-title")):
            result = animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], 20_000_002, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["new_episode_count"], 1)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select editorial_status from anime where id=20000002").fetchone()[0], "needs_review")
            self.assertEqual(con.execute("select count(*) from content_update_events where anime_id=20000002 and event_type='new_title'").fetchone()[0], 1)

    def test_full_requires_yummy_discovery_but_extended_does_not(self):
        full = self.create_job("full")
        self.discover(full, 1, self.listing_html(701))
        animego_scans.submit_scan_result(self.db_path, full["job"]["id"], full["token"], {"anime_id": 701, "episodes": []}, server.PLAYER_HOSTS)
        self.discover(full, 2, not_found=True)
        with self.assertRaisesRegex(ValueError, "Yummy"):
            animego_scans.complete_scan_job(self.db_path, full["job"]["id"], full["token"], {})
        with patch.object(animego_scans.yummy, "fetch_json", return_value={"response": [{"anime_id": 3, "anime_url": "new", "title": "New"}]}):
            animego_scans.discover_yummy_titles(self.db_path, full["job"]["id"], full["token"], 1)
        with patch.object(animego_scans.yummy, "fetch_modern_anime", return_value=({"anime_id": 3, "anime_url": "new", "title": "New", "episodes": {"count": 1}, "videos": []}, "https://api.yani.tv/anime/new")):
            animego_scans.resolve_assigned_source(self.db_path, full["job"]["id"], full["token"], 20_000_003, server.PLAYER_HOSTS)
        self.assertEqual(animego_scans.complete_scan_job(self.db_path, full["job"]["id"], full["token"], {})["job"]["status"], "completed")

    def test_full_scan_renews_idle_lease_when_progress_is_saved(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        self.add_title(1)
        self.add_title(2)
        job = self.create_job("full", now=now)
        first = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"],
                                                   {"anime_id": 1, "episodes": []}, server.PLAYER_HOSTS,
                                                   now=now + dt.timedelta(hours=23))
        self.assertGreater(dt.datetime.fromisoformat(first["job"]["expires_at"]), now + dt.timedelta(hours=24))
        second = animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"],
                                                    {"anime_id": 2, "episodes": []}, server.PLAYER_HOSTS,
                                                    now=now + dt.timedelta(hours=25))
        self.assertEqual(second["job"]["checked_items"], 2)

    def test_existing_full_job_does_not_gain_new_discovery_requirement(self):
        job = self.create_job("full")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from animego_scan_job_modes where job_id=?", (job["job"]["id"],))
            con.commit()
        self.discover(job, 1, self.listing_html(701))
        animego_scans.submit_scan_result(self.db_path, job["job"]["id"], job["token"], {"anime_id": 701, "episodes": []}, server.PLAYER_HOSTS)
        self.discover(job, 2, not_found=True)
        self.assertEqual(animego_scans.complete_scan_job(self.db_path, job["job"]["id"], job["token"], {})["job"]["status"], "completed")

    def test_yummy_list_collision_does_not_discard_other_source(self):
        self.add_title(20_000_001, source="animego")
        job = self.create_job("full")
        listing = {"response": [{"anime_id": 1, "anime_url": "new", "title": "New"}]}
        with patch.object(animego_scans.yummy, "fetch_json", return_value=listing):
            with self.assertRaisesRegex(ValueError, "another source"):
                animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 1)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select source from anime where id=20000001").fetchone()[0], "animego")
            self.assertEqual(con.execute("select count(*) from animego_scan_pages where job_id=? and page<0", (job["job"]["id"],)).fetchone()[0], 0)

    def test_yummy_discovery_is_sequential_replayable_and_rejects_repeated_page(self):
        job = self.create_job("full")
        first = {"response": [{"anime_id": i, "anime_url": f"title-{i}", "title": f"Title {i}"} for i in range(1, 101)]}
        second = {"response": [{"anime_id": 101, "anime_url": "title-101", "title": "Title 101"}]}
        with patch.object(animego_scans.yummy, "fetch_json", side_effect=[first, first, second]) as fetch:
            with self.assertRaisesRegex(ValueError, "sequential"):
                animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 2)
            page1 = animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 1)
            replay = animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 1)
            self.assertEqual(page1, replay)
            self.assertFalse(page1["done"])
            with self.assertRaises(animego_scans.ScanSourceUnavailable):
                animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 2)
            page2 = animego_scans.discover_yummy_titles(self.db_path, job["job"]["id"], job["token"], 2)
        self.assertEqual(fetch.call_count, 3)
        self.assertTrue(page2["done"])
        self.assertEqual(page2["job"]["total_items"], 101)
        self.assertEqual([task["anime_id"] for task in page2["tasks"]], [20_000_101])

    def test_source_check_cannot_change_title_when_identity_changes_during_fetch(self):
        anime_id = 20_000_001
        self.add_title(anime_id, source="yummyanime")
        page = "https://ru.yummyani.me/catalog/item/fixture"
        with closing(server.connect(self.db_path)) as con:
            con.execute("update anime set url=?,source_id='yummyani:1' where id=?", (page, anime_id))
            con.commit()
        job = self.create_job("full")
        data = {"anime_id": 1, "anime_url": "fixture", "title": "Fixture", "episodes": {"count": 1},
                "videos": [{"number": 1, "video_id": 1, "iframe_url": "https://kodikplayer.com/serial/1/secret/720p"}]}
        def change_identity(*_args, **_kwargs):
            with closing(server.connect(self.db_path)) as con:
                con.execute("update anime set url='https://ru.yummyani.me/catalog/item/changed' where id=?", (anime_id,))
                con.commit()
            return data, "https://api.yani.tv/anime/fixture"
        with patch.object(animego_scans.yummy, "fetch_modern_anime", side_effect=change_identity):
            with self.assertRaisesRegex(ValueError, "source changed"):
                animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], anime_id, server.PLAYER_HOSTS)
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select status from animego_scan_job_items where job_id=? and anime_id=?", (job["job"]["id"], anime_id)).fetchone()[0], "pending")
            self.assertEqual(con.execute("select count(*) from episodes where anime_id=?", (anime_id,)).fetchone()[0], 0)

    def test_source_check_is_bounded_to_one_concurrent_fetch(self):
        self.add_title(20_000_001, source="yummyanime")
        job = self.create_job("full")
        self.assertTrue(animego_scans.SOURCE_FETCH_LIMIT.acquire(blocking=False))
        try:
            with self.assertRaises(animego_scans.ScanOperationBusyError):
                animego_scans.resolve_assigned_source(self.db_path, job["job"]["id"], job["token"], 20_000_001, server.PLAYER_HOSTS)
        finally:
            animego_scans.SOURCE_FETCH_LIMIT.release()

    def test_extended_scan_skips_recent_checks_except_personal_titles(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        for anime_id in range(1, 7):
            self.add_title(anime_id, source="kinogoo" if anime_id == 4 else "animego")
        self.set_library_state(1, watch_status="watching")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity")
            for anime_id, change_days in [(1, 93), (2, 5), (3, 120), (5, 92)]:
                con.execute(
                    "insert into animego_title_scan_state(anime_id,last_changed_at,last_checked_at) values (?,?,?)",
                    (anime_id, animego_scans.iso_timestamp(now - dt.timedelta(days=change_days)),
                     animego_scans.iso_timestamp(now)),
                )
            for anime_id, event_type, change_days in [
                (2, "new_episode", 120),
                (3, "new_provider", 2),
                (4, "new_translation", 93),
                (6, "new_title", 1),
            ]:
                con.execute(
                    "insert into content_update_events(event_type,anime_id,occurred_at,dedupe_key) values (?,?,?,?)",
                    (event_type, anime_id, animego_scans.iso_timestamp(now - dt.timedelta(days=change_days)),
                     f"full-recency-{anime_id}"),
                )
            con.commit()
            full = animego_scans.select_scan_items(con, "extended", self.user["id"], now=now)
            partial = animego_scans.select_scan_items(con, "partial", self.user["id"], now=now)
        self.assertEqual({anime_id for anime_id, _ in full}, {1, 4, 6})
        self.assertIn((1, "personal"), partial)
        job = self.create_job("extended", now=now)
        self.assertEqual({task["anime_id"] for task in job["tasks"]}, {1, 4, 6})
        self.assertEqual(job["job"]["total_items"], 3)
        self.assertTrue(job["discovery"])

    def test_extended_scan_includes_unknown_and_excludes_confirmed_completed(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        self.add_title(1, status="Онгоинг")
        self.add_title(2, source="kinogoo", status="Вышел")
        self.set_library_state(1, watch_status="watching")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity")
            full = animego_scans.select_scan_items(con, "extended", self.user["id"], now=now)
            partial = animego_scans.select_scan_items(con, "partial", self.user["id"], now=now)
        self.assertEqual(full, [(1, "full")])
        self.assertIn((1, "personal"), partial)

    def test_extended_scan_recency_includes_other_canonical_source(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        self.add_title(1)
        self.add_title(2)
        self.add_title(3)
        self.add_title(20_000_001, source="yummyanime")
        self.add_title(20_000_003, source="yummyanime")
        self.add_title(30_000_002, source="kinogoo")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity")
            for anime_id, days in [(1, 120), (2, 120), (3, 120), (20_000_001, 1), (30_000_002, 120)]:
                con.execute(
                    "insert into content_update_events(event_type,anime_id,occurred_at,dedupe_key) values (?,?,?,?)",
                    ("new_episode", anime_id, animego_scans.iso_timestamp(now - dt.timedelta(days=days)),
                     f"canonical-recency-{anime_id}"),
                )
            con.execute(
                "insert into animego_title_scan_state(anime_id,last_changed_at) values (?,?)",
                (20_000_003, animego_scans.iso_timestamp(now - dt.timedelta(days=2))),
            )
            con.commit()
            full = animego_scans.select_scan_items(
                con, "extended", self.user["id"], now=now,
                variant_map={1: 1, 20_000_001: 1, 30_000_002: 1, 2: 2, 3: 3, 20_000_003: 3},
            )
        self.assertEqual(set(full), {(x, "full") for x in (1, 2, 3, 20_000_001, 20_000_003, 30_000_002)})

    def test_extended_scan_uses_source_date_from_linked_title(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        self.add_title(1)
        self.add_title(2)
        self.add_title(20_000_001, source="yummyanime")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity")
            title_activity.record_source_date(con, 20_000_001, "2026-11-10", now, source_kind="yummy-sitemap")
            con.commit()
            full = animego_scans.select_scan_items(
                con, "extended", self.user["id"], now=now, variant_map={1: 1, 20_000_001: 1, 2: 2},
            )
        self.assertEqual(set(full), {(x, "full") for x in (1, 2, 20_000_001)})

    def test_extended_scan_compares_event_timestamps_in_utc(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        self.add_title(1)
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity")
            for event_type, changed, key in [
                ("new_episode", "2026-08-15T14:00:00+03:00", "older-offset"),
                ("new_provider", "2026-08-15T12:15:00+00:00", "recent-utc"),
            ]:
                con.execute(
                    "insert into content_update_events(event_type,anime_id,occurred_at,dedupe_key) values (?,1,?,?)",
                    (event_type, changed, key),
                )
            con.commit()
            full = animego_scans.select_scan_items(con, "extended", self.user["id"], now=now)
        self.assertEqual(full, [(1, "full")])

    def test_full_scan_cutoff_uses_calendar_months_and_clamps_short_months(self):
        self.assertEqual(scan_observations.one_month_after(dt.datetime(2026, 1, 31, 12, tzinfo=dt.timezone.utc)),
                         dt.datetime(2026, 2, 28, 12, tzinfo=dt.timezone.utc))
        self.assertEqual(scan_observations.one_month_after(dt.datetime(2024, 1, 31, 12, tzinfo=dt.timezone.utc)),
                         dt.datetime(2024, 2, 29, 12, tzinfo=dt.timezone.utc))
        self.assertEqual(scan_observations.one_month_after(dt.datetime(2026, 12, 15, 12, tzinfo=dt.timezone.utc)),
                         dt.datetime(2027, 1, 15, 12, tzinfo=dt.timezone.utc))

    def test_extended_scan_checks_later_canonical_variant_batches(self):
        now = dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc)
        self.add_title(1)
        self.add_title(2)
        variant_ids = list(range(20_001_000, 20_001_950))
        mapping = {1: 1, 2: 2, **{anime_id: 2 for anime_id in variant_ids}}
        with closing(server.connect(self.db_path)) as con:
            con.executemany(
                "insert into anime(id,slug,title,url,source,source_id,scraped_at) values (?,?,?,?,?,?,?)",
                ((anime_id, f"variant-{anime_id}", f"Variant {anime_id}",
                  f"https://yummyani.me/{anime_id}", "yummyanime", str(anime_id),
                  animego_scans.iso_timestamp(now)) for anime_id in variant_ids),
            )
            con.execute("delete from title_content_activity")
            for anime_id, days in [(1, 120), (2, 120), (variant_ids[-1], 1)]:
                con.execute(
                    "insert into content_update_events(event_type,anime_id,occurred_at,dedupe_key) values (?,?,?,?)",
                    ("new_episode", anime_id, animego_scans.iso_timestamp(now - dt.timedelta(days=days)),
                     f"variant-batch-{anime_id}"),
                )
            con.commit()
            full = animego_scans.select_scan_items(
                con, "extended", self.user["id"], now=now, variant_map=mapping,
            )
        self.assertEqual({anime_id for anime_id, _ in full}, {1, 2, *variant_ids})

    def test_extended_discovery_does_not_requeue_a_known_inactive_title(self):
        now = animego_scans.now_utc()
        self.add_title(9, status="Вышел")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity")
            con.execute(
                "insert into content_update_events(event_type,anime_id,occurred_at,dedupe_key) values ('new_episode',9,?,?)",
                (animego_scans.iso_timestamp(now - dt.timedelta(days=120)), "inactive-discovery-9"),
            )
            con.commit()
        job = self.create_job("extended", now=now)
        self.assertEqual(job["tasks"], [])
        result = self.discover(job, 1, self.listing_html(9, 10))
        self.assertEqual([task["anime_id"] for task in result["tasks"]], [10])

    def test_partial_skips_completed_even_when_personal_or_current(self):
        now = dt.datetime(2026, 10, 16, tzinfo=dt.timezone.utc)
        for anime_id, status, release in [
            (1, "Вышел", "с 10 января 2025 по 4 июля 2025"),
            (2, "Завершён", "с 1 января 2026 по 16 сентября 2026"),
            (3, "Вышел", "с 1 января 2026"),
            (4, "Онгоинг", "с 1 января 2025 по 4 июля 2025"),
            (5, "Выпуск завершён", "с 1 января 2025 по 4 июля 2025"),
        ]:
            self.add_title(anime_id, status=status, source="kinogoo" if anime_id == 5 else "animego")
            self.set_library_state(anime_id, watch_status="watching")
            with closing(server.connect(self.db_path)) as con:
                con.execute("insert into anime_fields(anime_id,label,value) values (?, 'Выпуск', ?)", (anime_id, release))
                con.commit()
        with closing(server.connect(self.db_path)) as con:
            selected = animego_scans.select_scan_items(con, "partial", self.user["id"], current_anime_id=1, now=now)
            full = animego_scans.select_scan_items(con, "full", self.user["id"], now=now)
        self.assertEqual({i for i, _ in selected}, {4})
        self.assertEqual({i for i, _ in full}, {1, 2, 3, 4, 5})

    def test_partial_handles_completed_release_formats_from_job_140(self):
        now = dt.datetime(2026, 10, 17, tzinfo=dt.timezone.utc)
        cases = [
            ("2021", "Сериал", True),
            ("2022–2023", "Сериал", True),
            ("2022 - 2023", "Сериал", True),
            ("2022—2023", "Сериал", True),
            ("27 февраля 2020", "Спешл", True),
            ("27 марта 2024", "Спешл", True),
            ("6 октября 2023", "Фильм", True),
            ("27 февраля 2026", "Фильм", True),
            ("с 4 июля 2026 по 19 сентября 2026", "TV Сериал", False),
            ("17 сентября 2026", "Фильм", False),
            ("16 сентября 2026", "Фильм", True),
            ("2026", "Сериал", False),
            ("2027", "Сериал", False),
            ("2023–2022", "Сериал", False),
            ("0000", "Сериал", False),
            ("2022–", "Сериал", False),
            ("с 1 января 2020", "Спешл", False),
            ("1 января 2020", "TV Сериал", False),
            ("31 февраля 2020", "Фильм", False),
            ("", "Фильм", False),
        ]
        for anime_id, (release, kind, excluded) in enumerate(cases, 1):
            self.add_title(anime_id, status="Вышел")
            self.set_library_state(anime_id, watch_status="watching")
            with closing(server.connect(self.db_path)) as con:
                con.execute("update anime set kind=? where id=?", (kind, anime_id))
                con.execute("insert into anime_fields(anime_id,label,value) values (?, 'Выпуск', ?)", (anime_id, release))
                con.commit()
            self.assertEqual(animego_scans.completed_over_month_ago(
                {"status": "Вышел", "release_period": release, "kind": kind}, now), excluded)
        with closing(server.connect(self.db_path)) as con:
            partial = animego_scans.select_scan_items(con, "partial", self.user["id"], current_anime_id=1, now=now)
            full = animego_scans.select_scan_items(con, "full", self.user["id"], now=now)
        self.assertEqual(partial, [])
        self.assertEqual(len(full), len(cases))
        for release in ["2021", "2022–2023", "27 февраля 2020"]:
            self.assertFalse(animego_scans.completed_over_month_ago(
                {"status": "Онгоинг", "release_period": release, "kind": "Фильм"}, now))
        row = {"status": "Выпуск завершён", "release_period": "2025", "kind": "Сериал"}
        self.assertFalse(animego_scans.completed_over_month_ago(row, dt.datetime(2026, 1, 30)))
        self.assertTrue(animego_scans.completed_over_month_ago(row, dt.datetime(2026, 1, 31)))

    def test_global_lease_conflicts_until_job_completes(self):
        self.add_title(1)
        first = self.create_job()
        with self.assertRaises(animego_scans.ScanConflictError):
            self.create_job()
        with self.assertRaisesRegex(ValueError, "pending titles"):
            animego_scans.complete_scan_job(
                self.db_path, first["job"]["id"], first["token"], {}
            )
        still_running = animego_scans.get_scan_job(self.db_path, first["job"]["id"], first["token"])
        self.assertEqual(still_running["job"]["status"], "running")
        animego_scans.submit_scan_result(
            self.db_path, first["job"]["id"], first["token"],
            {"anime_id": 1, "episodes": []}, server.PLAYER_HOSTS,
        )
        self.discover(first, 1, self.listing_html(1))
        self.discover(first, 2, not_found=True)
        completed = animego_scans.complete_scan_job(
            self.db_path, first["job"]["id"], first["token"], {}
        )
        self.assertEqual(completed["job"]["status"], "completed")
        repeated = animego_scans.complete_scan_job(
            self.db_path, first["job"]["id"], first["token"], {}
        )
        self.assertEqual(repeated["job"], completed["job"])
        second = self.create_job()
        self.assertEqual(second["job"]["status"], "running")

    def test_zero_work_job_completes_immediately_without_holding_lease(self):
        self.add_title(1, status="Завершён", episodes_text="1", playable=True)
        first = self.create_job("partial")
        self.assertEqual(first["tasks"], [])
        self.assertEqual(first["job"]["status"], "completed")
        self.assertEqual(first["job"]["total_items"], 0)
        second = self.create_job("partial")
        self.assertEqual(second["job"]["status"], "completed")
        con = server.connect(self.db_path)
        try:
            statuses = [
                row[0]
                for row in con.execute(
                    "select status from content_update_runs order by id"
                ).fetchall()
            ]
        finally:
            con.close()
        self.assertEqual(statuses[-2:], ["success", "success"])

    def test_new_episode_is_additive_attributed_idempotent_and_emits_update(self):
        self.add_title(5)
        job = self.create_job()
        payload = self.result_payload(5, 502)
        result = animego_scans.submit_scan_result(
            self.db_path,
            job["job"]["id"],
            job["token"],
            payload,
            server.PLAYER_HOSTS,
        )
        self.assertEqual(result["result"]["new_episode_count"], 1)
        self.assertEqual(result["result"]["new_provider_count"], 1)

        repeated = animego_scans.submit_scan_result(
            self.db_path,
            job["job"]["id"],
            job["token"],
            payload,
            server.PLAYER_HOSTS,
        )
        self.assertEqual(repeated["result"]["status"], "already_processed")

        con = server.connect(self.db_path)
        try:
            episode = con.execute("select * from episodes where id = 502").fetchone()
            attribution = con.execute(
                "select * from animego_episode_additions where source_episode_id = 502"
            ).fetchone()
            provider_attribution = con.execute(
                "select * from animego_provider_additions where source_episode_id = 502"
            ).fetchone()
            event = con.execute(
                "select * from content_update_events where anime_id = 5 and episode_id = 502"
            ).fetchone()
            counts = con.execute(
                "select count(*) from video_sources where episode_id = 502"
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(episode["anime_id"], 5)
        self.assertEqual(attribution["user_id"], self.user["id"])
        self.assertEqual(provider_attribution["user_id"], self.user["id"])
        self.assertEqual(event["event_type"], "new_episode")
        self.assertEqual(counts, 1)

    def test_placeholder_provider_fill_only_makes_episode_playable_and_attributed(self):
        self.add_title(7, status="Завершён", placeholder=True)
        job = self.create_job("full")
        provider = self.provider(provider_id="provider-7", translation_id=1)
        provider["provider_title"] = "Changed provider title"
        provider["translation_title"] = "Changed translation"
        result = animego_scans.submit_scan_result(
            self.db_path,
            job["job"]["id"],
            job["token"],
            self.result_payload(7, 701, provider=provider, title="Changed episode title"),
            server.PLAYER_HOSTS,
        )
        self.assertEqual(result["result"]["new_episode_count"], 1)
        self.assertEqual(result["result"]["new_provider_count"], 1)

        con = server.connect(self.db_path)
        try:
            episode = con.execute("select * from episodes where id = 701").fetchone()
            source = con.execute(
                "select * from video_sources where episode_id = 701"
            ).fetchone()
            episode_audit = con.execute(
                "select * from animego_episode_additions where source_episode_id = 701"
            ).fetchone()
            provider_audit = con.execute(
                "select * from animego_provider_additions where source_episode_id = 701"
            ).fetchone()
        finally:
            con.close()
        self.assertEqual(episode["title"], "Original episode title")
        self.assertEqual(episode["has_video"], 1)
        self.assertIsNone(episode["unavailable_reason"])
        self.assertEqual(source["provider_title"], "Original provider")
        self.assertEqual(source["translation_title"], "Dream Cast")
        self.assertEqual(source["embed_url"], provider["embed_url"])
        self.assertEqual(episode_audit["user_id"], self.user["id"])
        self.assertEqual(provider_audit["video_source_id"], source["id"])

    def test_existing_playable_episode_metadata_is_not_overwritten(self):
        self.add_title(8, playable=True)
        job = self.create_job()
        result = animego_scans.submit_scan_result(
            self.db_path,
            job["job"]["id"],
            job["token"],
            self.result_payload(8, 801, title="Changed by client"),
            server.PLAYER_HOSTS,
        )
        self.assertEqual(result["result"]["new_episode_count"], 0)
        self.assertEqual(result["result"]["new_provider_count"], 1)
        con = server.connect(self.db_path)
        try:
            episode = con.execute("select * from episodes where id = 801").fetchone()
        finally:
            con.close()
        self.assertEqual(episode["title"], "Original episode title")

    def test_full_refreshes_existing_provider_without_counting_it_as_new(self):
        self.add_title(8, playable=True)
        job = self.create_job()
        provider = self.provider("provider-8", 1)
        result = animego_scans.submit_scan_result(
            self.db_path, job["job"]["id"], job["token"],
            self.result_payload(8, 801, provider=provider), server.PLAYER_HOSTS,
        )
        self.assertEqual(result["result"]["new_episode_count"], 0)
        self.assertEqual(result["result"]["new_provider_count"], 0)
        with closing(server.connect(self.db_path)) as con:
            row = con.execute("select embed_url from video_sources where episode_id=801").fetchone()
        self.assertEqual(row[0], provider["embed_url"])

    def test_scan_refreshes_matching_provider_when_older_address_also_exists(self):
        self.add_title(8, playable=True)
        provider = self.provider("provider-8", 1)
        older_url = "https://kodikplayer.com/serial/1/older-token/720p"
        previous_url = provider["embed_url"].replace("new-secret-token", "previous-token")
        with closing(server.connect(self.db_path)) as con:
            con.execute(
                "update video_sources set embed_url=?, embed_url_redacted=? where episode_id=801",
                (older_url, scrape_animego.redact_embed_url(older_url)),
            )
            con.execute(
                """insert into video_sources (
                    anime_id, episode_id, provider_id, provider_title, translation_id,
                    translation_title, embed_host, embed_url, embed_url_redacted, scraped_at
                ) values (8, 801, 'provider-8', 'Previous title', 1, 'Previous voice',
                          'kodikplayer.com', ?, ?, ?)""",
                (previous_url, provider["embed_url_redacted"], animego_scans.iso_timestamp()),
            )
            con.commit()
        job = self.create_job("extended")
        args = (self.db_path, job["job"]["id"], job["token"])
        payload = self.result_payload(8, 801, provider=provider)

        result = animego_scans.submit_scan_result(*args, payload, server.PLAYER_HOSTS)
        replay = animego_scans.submit_scan_result(*args, payload, server.PLAYER_HOSTS)

        self.assertEqual(result["result"]["status"], "completed")
        self.assertEqual(result["result"]["new_episode_count"], 0)
        self.assertEqual(result["result"]["new_provider_count"], 0)
        self.assertEqual(replay["result"]["status"], "already_processed")
        self.assertEqual(replay["job"]["checked_items"], 1)
        with closing(server.connect(self.db_path)) as con:
            rows = con.execute(
                "select embed_url, provider_title from video_sources where episode_id=801 order by id"
            ).fetchall()
            self.assertEqual([(row[0], row[1]) for row in rows], [
                (older_url, "Original provider"),
                (provider["embed_url"], provider["provider_title"]),
            ])
            self.assertEqual(con.execute("select count(*) from animego_provider_additions").fetchone()[0], 0)

    def test_scan_fills_matching_placeholder_without_overwriting_other_player(self):
        self.add_title(8, playable=True)
        provider = self.provider("provider-8", 1)
        older_url = "https://kodikplayer.com/serial/1/older-token/720p"
        with closing(server.connect(self.db_path)) as con:
            con.execute(
                "update video_sources set embed_url=?, embed_url_redacted=? where episode_id=801",
                (older_url, scrape_animego.redact_embed_url(older_url)),
            )
            con.execute(
                """insert into video_sources (
                    anime_id, episode_id, provider_id, translation_id,
                    embed_url_redacted, scraped_at
                ) values (8, 801, 'provider-8', 1, ?, ?)""",
                (provider["embed_url_redacted"], animego_scans.iso_timestamp()),
            )
            con.commit()
        job = self.create_job("full")

        result = animego_scans.submit_scan_result(
            self.db_path, job["job"]["id"], job["token"],
            self.result_payload(8, 801, provider=provider), server.PLAYER_HOSTS,
        )

        self.assertEqual(result["result"]["status"], "completed")
        self.assertEqual(result["result"]["new_episode_count"], 0)
        self.assertEqual(result["result"]["new_provider_count"], 1)
        with closing(server.connect(self.db_path)) as con:
            urls = [row[0] for row in con.execute(
                "select embed_url from video_sources where episode_id=801 order by id"
            )]
        self.assertEqual(urls, [older_url, provider["embed_url"]])

    def test_unsupported_provider_only_fails_its_assigned_item(self):
        self.add_title(9)
        self.add_title(10)
        job = self.create_job()
        provider = self.provider()
        provider.update(
            {
                "embed_url": "https://unsupported.example/fixture-token",
            }
        )
        route = f"/api/animego-scans/{job['job']['id']}/results"
        body = json.dumps(self.result_payload(9, 902, provider=provider)).encode()
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {job['token']}"}
        status, _, raw = self.request("POST", route, headers=headers, body=body)
        result = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertIn("недопустимыми адресами: 1", result["result"]["error"])
        self.assertNotIn(b"fixture-token", raw)
        status, _, raw = self.request("POST", route, headers=headers, body=body)
        replay = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(replay["result"]["item_status"], "failed")
        self.assertEqual(replay["job"]["checked_items"], 1)
        body = json.dumps(self.result_payload(10, 1002)).encode()
        status, _, raw = self.request("POST", route, headers=headers, body=body)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["result"]["status"], "completed")
        con = server.connect(self.db_path)
        try:
            item = con.execute(
                "select * from animego_scan_job_items where job_id = ? and anime_id = 9",
                (job["job"]["id"],),
            ).fetchone()
            episode = con.execute("select 1 from episodes where id = 902").fetchone()
        finally:
            con.close()
        self.assertEqual(item["status"], "failed")
        self.assertIsNone(episode)

    def test_bad_player_and_card_preserve_valid_episodes_without_certifying_coverage(self):
        self.add_title(9, title="Existing title")
        job = self.create_job()
        args = (self.db_path, job["job"]["id"], job["token"])
        body = self.result_payload(9, 902)
        player = body["episodes"][0]["providers"][0]
        player["embed_url"] = "https://kodikplayer.com:443/serial/1/fixture-token/720p?hash="
        bad = {**self.provider("unsupported"), "embed_url": "https://unsupported.example/player"}
        body["episodes"][0]["providers"].append(bad)
        body["episodes"] += self.result_payload(9, 903, provider=bad)["episodes"]
        body["detail_html"] = "<html>unrecognized page</html>"
        body["full_content_checked"] = True

        result = animego_scans.submit_scan_result(*args, body, server.PLAYER_HOSTS)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertEqual(result["result"]["new_episode_count"], 1)
        self.assertEqual(result["result"]["new_provider_count"], 1)
        self.assertIn("недопустимыми адресами: 2", result["result"]["error"])
        self.assertIn("карточку AnimeGO", result["result"]["error"])
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select title from anime where id=9").fetchone()[0], "Existing title")
            sources = con.execute("select episode_id, embed_host, embed_url_redacted from video_sources where anime_id=9").fetchall()
            self.assertEqual([tuple(row) for row in sources],
                             [(902, "kodikplayer.com:443", scrape_animego.redact_embed_url(player["embed_url"]))])
            self.assertIsNone(con.execute("select 1 from scan_source_observations where anime_id=9").fetchone())

    def test_complete_stop_records_summary_errors_without_counting_them_checked(self):
        self.add_title(10)
        self.add_title(11)
        job = self.create_job()
        failed = animego_scans.submit_scan_result(
            self.db_path,
            job["job"]["id"],
            job["token"],
            {"anime_id": 10, "episodes": [], "error": "title fetch failed"},
            server.PLAYER_HOSTS,
        )
        self.assertEqual(failed["job"]["checked_items"], 1)
        stopped = animego_scans.complete_scan_job(
            self.db_path,
            job["job"]["id"],
            job["token"],
            {"stopped": True, "errors": [{"anime_id": 11, "message": "stopped by user"}]},
        )
        self.assertEqual(stopped["job"]["status"], "stopped")
        self.assertEqual(stopped["job"]["checked_items"], 1)
        self.assertEqual(stopped["job"]["error_count"], 2)
        con = server.connect(self.db_path)
        try:
            rows = {
                row["anime_id"]: row
                for row in con.execute(
                    "select * from animego_scan_job_items where job_id = ?",
                    (job["job"]["id"],),
                ).fetchall()
            }
        finally:
            con.close()
        self.assertIsNotNone(rows[10]["checked_at"])
        self.assertIsNone(rows[11]["checked_at"])
        self.assertEqual(rows[11]["status"], "failed")

    def test_extension_zip_is_deterministic_and_excludes_hidden_files(self):
        extension_root = Path(self.tmpdir.name) / "extension"
        extension_root.mkdir()
        (extension_root / "manifest.json").write_text('{"manifest_version":3}', encoding="utf-8")
        (extension_root / "worker.js").write_text("export {};", encoding="utf-8")
        (extension_root / ".secret").write_text("no", encoding="utf-8")
        first = animego_scans.build_extension_zip(extension_root)
        second = animego_scans.build_extension_zip(extension_root)
        self.assertEqual(first, second)
        with zipfile.ZipFile(io.BytesIO(first)) as archive:
            self.assertEqual(
                archive.namelist(),
                ["animego-scanner/manifest.json", "animego-scanner/worker.js"],
            )

    def test_http_rejects_old_scanner_before_creating_any_job(self):
        cookie = {"Cookie": f"{server.SESSION_COOKIE_NAME}={self.session_token()}", "Content-Type": "application/json"}
        for version in (None, "0.5.15", "0.5.16", "invalid"):
            status, _, raw = self.request("POST", "/api/animego-scans", headers=cookie,
                                          body=json.dumps({"mode": "full", "scanner_version": version}).encode("utf-8"))
            self.assertEqual(status, 426)
            self.assertIn("Обновите", json.loads(raw)["error"])
        with closing(server.connect(self.db_path)) as con:
            self.assertEqual(con.execute("select count(*) from animego_scan_jobs").fetchone()[0], 0)

    def test_operator_scan_grant_is_scoped_and_expires(self):
        path = "/api/catalog-scans"
        cookie = {"Cookie": f"{server.SESSION_COOKIE_NAME}={self.session_token()}"}
        with patch.dict(os.environ, {
            "ANIME_ADMIN_EMAIL": self.user["email"],
            server.GOOGLE_AUTH_STATE_SECRET_ENV: "x" * 32,
        }):
            self.assertEqual(self.request("POST", path, headers=cookie)[0], 401)
            with patch.object(server.time, "time", return_value=1000):
                expired = server.issue_catalog_scan_grant()
            self.assertEqual(self.request("POST", path, headers={"Authorization": f"Bearer {expired}"})[0], 401)
            grant = server.issue_catalog_scan_grant()
            headers = {"Authorization": f"Bearer {grant}"}
            self.assertEqual(self.request("GET", "/api/me", headers=headers)[0], 401)
            self.assertEqual(self.request("POST", path, headers=headers, body=b'{"user_id":2}')[0], 400)
            self.assertEqual(self.request("POST", path, headers=headers, body=b'{"mode":[]}')[0], 400)
            self.assertEqual(self.request("POST", path, headers=headers)[0], 201)
        with closing(server.connect(self.db_path)) as con:
            row = con.execute("select user_id, mode from animego_scan_jobs").fetchone()
            self.assertEqual(tuple(row), (self.user["id"], "partial"))

    def test_operator_client_runs_all_modes_through_http_and_persists_results(self):
        self.add_title(70, playable=True)
        self.set_library_state(70, favorite=True)
        player = (
            '<select name="series"><option value="7002" selected></option></select>'
            '<i class="player-video-bar__item" data-episode="7002" data-episode-number="2"></i>'
            '<i class="player-video-bar__item" data-episode="7003" data-episode-number="3"></i>'
            '<i data-player="https://kodikplayer.com/serial/70/new-player/720p" '
            'data-provider="kodik" data-ptranslation="1" data-translation-title="Dream Cast"></i>'
        )
        yummy_card = {"anime_id": 1, "anime_url": "fixture", "title": "Yummy discovery"}
        yummy_data = {
            **yummy_card, "episodes": {"count": 1},
            "videos": [{"number": 1, "video_id": 99, "iframe_url": "//vkvideo.ru/video_ext.php?oid=-123&id=456",
                        "data": {"player": "Плеер VK", "dubbing": "Субтитры"}}],
        }

        def source(url, _host, **_kwargs):
            if url.endswith("/player/videos/7003"):
                return json.dumps({"data": {
                    "content": "",
                    "content_online": "<p>Эпизод выйдет 1 января 2099 12:15 (Москва)</p>",
                }})
            if "/player/" in url:
                return json.dumps({"data": {"content": player}})
            if url.endswith(("/anime", "/anime/2")):
                return self.listing_html(70)
            return "<h1>Fixture title</h1>"

        def api(url, token, *, payload, **_kwargs):
            status, _, raw = self.request(
                "POST", urlsplit(url).path, headers={"Authorization": f"Bearer {token}"},
                body=json.dumps(payload).encode(),
            )
            self.assertIn(status, {200, 201}, raw)
            return status, json.loads(raw)

        with patch.dict(os.environ, {
            "ANIME_ADMIN_EMAIL": self.user["email"],
            server.GOOGLE_AUTH_STATE_SECRET_ENV: "x" * 32,
        }), patch.object(catalog_scan, "read_source", side_effect=source) as collector, patch.object(
            catalog_scan, "bearer_request", side_effect=api,
        ), patch.object(animego_scans.yummy, "fetch_json", return_value={"response": [yummy_card]}), patch.object(
            animego_scans.yummy, "fetch_modern_anime", return_value=(yummy_data, "https://api.yani.tv/anime/fixture"),
        ):
            for mode in ("partial", "extended", "full"):
                with self.subTest(mode=mode):
                    collector.reset_mock()
                    job = catalog_scan.run_scan("https://example.test", server.issue_catalog_scan_grant(), mode)
                    self.assertEqual(job["status"], "completed")
                    self.assertEqual(job["checked_items"], 2 if mode == "full" else 1)
                    self.assertEqual(job["error_count"], 0)
                    self.assertEqual(
                        any(call.args[0].endswith("/anime/2") for call in collector.call_args_list),
                        mode != "partial",
                    )
            with patch.object(catalog_scan, "collect_task", side_effect=catalog_scan.SourceBlocked("AnimeGO HTTP 403")):
                with self.assertRaises(catalog_scan.SourceBlocked):
                    catalog_scan.run_scan("https://example.test", server.issue_catalog_scan_grant(), "partial")
        with closing(server.connect(self.db_path)) as con:
            saved = con.execute("select id from episodes where anime_id=70 order by id").fetchall()
            self.assertEqual([row[0] for row in saved], [7001, 7002])
            self.assertIsNotNone(con.execute("select id from anime where source_id='yummyani:1'").fetchone())
            self.assertEqual(con.execute("select status from animego_scan_jobs order by id desc limit 1").fetchone()[0],
                             "stopped")

    def test_operator_client_keeps_first_allowed_address_of_duplicate_players(self):
        self.add_title(71, title="Fixture")
        job = self.create_job("partial", current_anime_id=71)
        task = job["tasks"][0]
        bad = "https://unsupported.example/player"
        first = "https://kodikplayer.com/serial/71/fixture-one/720p"
        second = "https://kodikplayer.com/serial/71/fixture-two/720p"
        listing = (
            '<select name="series"><option value="711" selected></option></select>'
            + "".join(
                f'<i class="player-video-bar__item" data-episode="{710 + number}" '
                f'data-episode-number="{number}"></i>'
                for number in (1, 2, 3)
            )
        )

        def player(*addresses):
            return "".join(
                f'<i data-player="{address}" data-provider="kodik" data-ptranslation="1"></i>'
                for address in addresses
            )

        def source(url, _host, **_kwargs):
            if url == task["url"]:
                return "<h1>Fixture</h1>"
            content = {
                "/player/71": listing + player(bad, first, first, second),
                "/player/videos/712": player(second, bad, first),
                "/player/videos/713": player(bad, bad),
            }[urlsplit(url).path]
            return json.dumps({"data": {"content": content}})

        with patch.object(catalog_scan, "read_source", side_effect=source):
            action, payload = catalog_scan.collect_task(task)
        self.assertEqual(action, "results")
        with self.assertRaisesRegex(ValueError, "duplicate providers"):
            animego_scans.validate_result_payload(payload, 71, server.PLAYER_HOSTS)
        headers = {"Authorization": f"Bearer {job['token']}"}
        route = f"/api/animego-scans/{job['job']['id']}/results"
        status, _, raw = self.request("POST", route, headers=headers, body=json.dumps(payload).encode())
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)["result"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["new_episode_count"], 2)
        self.assertEqual(result["new_provider_count"], 2)
        self.assertIn("недопустимыми адресами: 3", result["error"])
        with closing(server.connect(self.db_path)) as con:
            sources = con.execute(
                "select episode_id, embed_url from video_sources where anime_id=71 order by episode_id"
            ).fetchall()
            self.assertEqual([tuple(row) for row in sources], [(711, first), (712, second)])
            self.assertIsNone(con.execute("select 1 from episodes where id=713").fetchone())
            self.assertIsNone(con.execute("select 1 from scan_source_observations where anime_id=71").fetchone())

    def test_operator_client_reports_missing_video_but_skips_future_notice(self):
        task = {"anime_id": 4074, "url": "https://animego.me/anime/fixture-4074", "title": "Fixture"}
        video = (
            '<i data-player="https://kodikplayer.com/serial/123/example/720p" '
            'data-provider="kodik" data-ptranslation="1"></i>'
        )
        queue = (
            '<select name="series"><option value="7" selected></option></select>'
            + "".join(
                f'<i class="player-video-bar__item" data-episode="{i + 4}" data-episode-number="{i}"></i>'
                for i in (3, 4, 5)
            ) + video
        )
        responses = {
            "/player/4074": {"content": queue},
            "/player/videos/8": {"content": "", "content_online": "<p>Нет видео</p>"},
            "/player/videos/9": {"content": "", "content_online": "<p>Эпизод выйдет 31 декабря 2099</p>"},
        }

        def source(url, _host, **_kwargs):
            path = urlsplit(url).path
            if path in responses:
                return json.dumps({"data": responses[path]})
            self.assertEqual(url, task["url"])
            return "<h1>Fixture</h1>"

        with patch.object(catalog_scan, "read_source", side_effect=source):
            payload = catalog_scan.collect_animego(task)
        self.assertEqual([item["episode"]["number"] for item in payload["episodes"]], ["3"])
        self.assertFalse(payload["full_content_checked"])
        self.assertEqual(payload["metadata_error"], "AnimeGO сообщает «Нет видео» для серий: 4.")

    def test_http_extended_scan_does_not_require_source_sitemaps(self):
        self.add_title(12)
        session = self.session_token()
        cookie = {"Cookie": f"{server.SESSION_COOKIE_NAME}={session}", "Content-Type": "application/json"}
        body = json.dumps({"mode": "extended", "scanner_version": "0.5.17"}).encode("utf-8")
        with closing(server.connect(self.db_path)) as con:
            con.execute("delete from title_content_activity where anime_id=12")
            con.commit()
        with patch.object(title_activity, "fetch_source_snapshots", side_effect=AssertionError("unexpected fetch")):
            status, _, raw = self.request("POST", "/api/animego-scans", headers=cookie, body=body)
        self.assertEqual(status, 201)
        self.assertIn(12, [task["anime_id"] for task in json.loads(raw)["tasks"]])

    def test_http_partial_scan_does_not_fetch_source_dates(self):
        self.add_title(12)
        cookie = {"Cookie": f"{server.SESSION_COOKIE_NAME}={self.session_token()}", "Content-Type": "application/json"}
        with patch.object(title_activity, "fetch_source_snapshots", side_effect=AssertionError("unexpected fetch")):
            status, _, _ = self.request("POST", "/api/animego-scans", headers=cookie,
                                        body=json.dumps({"mode": "partial", "scanner_version": "0.5.17"}).encode("utf-8"))
        self.assertEqual(status, 201)

    def test_http_full_scan_reports_existing_job_before_fetch(self):
        self.add_title(12)
        self.create_job()
        cookie = {"Cookie": f"{server.SESSION_COOKIE_NAME}={self.session_token()}", "Content-Type": "application/json"}
        with patch.object(title_activity, "fetch_source_snapshots", side_effect=AssertionError("unexpected fetch")):
            status, _, raw = self.request("POST", "/api/animego-scans", headers=cookie,
                                          body=json.dumps({"mode": "full", "scanner_version": "0.5.17"}).encode("utf-8"))
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(raw)["job"]["status"], "running")

    def test_http_create_status_setup_and_extension_download_auth(self):
        self.add_title(12)
        session = self.session_token()
        cookie = {"Cookie": f"{server.SESSION_COOKIE_NAME}={session}"}
        create_body = json.dumps({"mode": "full", "scanner_version": "0.5.17"}).encode("utf-8")
        with patch.object(title_activity, "fetch_source_snapshots", return_value={"animego": {}, "yummyanime": {}}):
            status, _, raw = self.request(
                "POST",
                "/api/animego-scans",
                headers={**cookie, "Content-Type": "application/json"},
                body=create_body,
            )
        self.assertEqual(status, 201)
        created = json.loads(raw)
        self.assertEqual(created["tasks"][0]["selection_reason"], "full")
        self.assertTrue(created["origin"].startswith("http://127.0.0.1:"))

        status, _, raw = self.request(
            "GET",
            f"/api/animego-scans/{created['job']['id']}",
            headers={"Authorization": f"Bearer {created['token']}"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["job"]["status"], "running")

        anonymous_setup, headers, _ = self.request("GET", "/scanner-setup")
        self.assertEqual(anonymous_setup, 302)
        self.assertTrue(headers["Location"].startswith("/login?next="))
        authenticated_setup, _, setup_body = self.request(
            "GET", "/scanner-setup", headers=cookie
        )
        self.assertEqual(authenticated_setup, 200)
        self.assertIn(b"AnimeGo", setup_body)
        self.assertIn(b"Safari 26", setup_body)
        self.assertIn(b"Add Temporary Extension", setup_body)

        anonymous_zip, _, _ = self.request("GET", "/api/animego-scanner-extension")
        self.assertEqual(anonymous_zip, 401)
        zip_status, zip_headers, zip_body = self.request(
            "GET", "/api/animego-scanner-extension", headers=cookie
        )
        self.assertEqual(zip_status, 200)
        self.assertEqual(zip_headers["Content-Type"], "application/zip")
        self.assertEqual(
            zip_headers["Content-Disposition"],
            'attachment; filename="animego-scanner.zip"',
        )
        with zipfile.ZipFile(io.BytesIO(zip_body)) as archive:
            self.assertIn("animego-scanner/manifest.json", archive.namelist())
            manifest = json.loads(archive.read("animego-scanner/manifest.json"))
        source_manifest = json.loads((server.SCANNER_EXTENSION_DIR / "manifest.json").read_text())
        self.assertEqual(manifest["version"], source_manifest["version"])
        self.assertEqual(
                    manifest["optional_host_permissions"], ["https://api.yani.tv/*", "https://animego.me/*", "https://kinogoo.fm/*", "https://api.nextembed.ws/*", "https://kinogoo.co/*", "https://api.atomics.ws/*"]
        )
        self.assertNotIn("https://animego.me/*", manifest["host_permissions"])
        self.assertEqual(
            manifest["browser_specific_settings"]["safari"]["strict_min_version"],
            "16.4",
        )

    def test_http_extended_recency_uses_personal_state_and_canonical_sources(self):
        now = animego_scans.now_utc()
        for primary, title in [(1, "Personal Shared"), (2, "Recent Shared"), (3, "Stale Shared")]:
            self.add_title(primary, title=title, playable=True)
            self.add_title(20_000_000 + primary, title=title, source="yummyanime", playable=True)
        self.set_library_state(20_000_001, favorite=True)
        with closing(server.connect(self.db_path)) as con:
            for anime_id in (1, 20_000_001, 2, 20_000_002, 3):
                con.execute("insert into animego_title_scan_state(anime_id,last_checked_at) values (?,?)",
                            (anime_id, animego_scans.iso_timestamp(now)))
            con.commit()
        session = self.session_token()
        status, _, raw = self.request(
            "POST", "/api/animego-scans",
            headers={"Cookie": f"{server.SESSION_COOKIE_NAME}={session}", "Content-Type": "application/json"},
            body=json.dumps({"mode": "extended", "scanner_version": "0.5.17"}).encode("utf-8"),
        )
        self.assertEqual(status, 201)
        self.assertEqual({task["anime_id"] for task in json.loads(raw)["tasks"]},
                         {1, 20_000_001, 3, 20_000_003})


if __name__ == "__main__":
    unittest.main()
