import json
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch, Mock

import kinogoo
import animego_scans
import server
from scripts import catalog_scan, http_safety
import test_animego_scans as fixtures


class KinogooParserTest(unittest.TestCase):
    def test_multi_season_import_is_separate_and_idempotent(self):
        page = '<h1>Example 1-2 сезон (2022)</h1><iframe src="https://api.nextembed.ws/embed/kp/123"></iframe>'
        playlist = 'seasons:' + json.dumps([
            {'season': 1, 'episodes': [{'id': 41, 'episode': '1', 'hls': 'x'}]},
            {'season': 2, 'episodes': [{'id': 42, 'episode': '1', 'hls': 'x'}]},
        ])
        with tempfile.TemporaryDirectory() as tmp, patch('kinogoo.requests.get') as get:
            get.side_effect = lambda url, **kwargs: Mock(status_code=200, text=playlist if 'nextembed' in url else page)
            db = Path(tmp) / 'catalog.sqlite'
            first = kinogoo.import_title(db, 'https://kinogoo.fm/123-example.html', 1)
            second = kinogoo.import_title(db, 'https://kinogoo.fm/123-example.html', 2)
            self.assertEqual(first['id'], 30000123)
            self.assertNotEqual(first['id'], second['id'])
            kinogoo.import_title(db, 'https://kinogoo.fm/123-example.html', 2)
            con = server.connect(db)
            try:
                self.assertEqual(con.execute('select count(*) from anime').fetchone()[0], 2)
                self.assertEqual(con.execute('select count(*) from episodes').fetchone()[0], 2)
                self.assertIsNone(con.execute('select year from anime where id=?', (second['id'],)).fetchone()[0])
                task = animego_scans.task_payloads(con, [(second['id'], 'full')])[0]
                self.assertEqual(task['season'], 2)
                self.assertEqual(task['known_episode_ids'], [])
            finally:
                con.close()

    def test_invalid_season(self):
        for season in (0, 100, -1, True, '2'):
            with self.assertRaises(ValueError):
                kinogoo.title_identity(123, season)

    def test_playlist_not_page_counter(self):
        html = 'seasons:' + json.dumps([{'season': 1, 'episodes': [
            {'id': 10, 'episode': '1', 'hls': 'https://example.test/a'},
            {'id': 11, 'episode': '2'},
        ]}])
        result = kinogoo.parse_episodes(html, 'https://api.nextembed.ws/embed/kp/123?geoBlock=RU%2CEE', 1)
        self.assertEqual([r['episode']['number'] for r in result], ['1'])
        self.assertIn('geoBlock=RU%2CEE', result[0]['providers'][0]['embed_url'])
        self.assertEqual(result[0]['episode']['id'], 1500000010)
        with self.assertRaises(ValueError):
            kinogoo.parse_episodes(html, 'https://api.nextembed.ws/embed/kp/123', 2)

    def test_url_boundary(self):
        self.assertEqual(kinogoo.page_id('https://kinogoo.fm/123-title.html'), 123)
        self.assertEqual(kinogoo.page_id('https://kinogoo.co/123-title.html'), 123)
        for url in ['http://kinogoo.fm/123-title.html', 'https://kinogoo.fm.evil/123-title.html',
                    'https://user@kinogoo.fm/123-title.html', 'https://kinogoo.fm/123-title.html?x=1',
                    'https://kinogoo.co.evil/123-title.html', 'https://sub.kinogoo.co/123-title.html',
                    'https://user@kinogoo.co/123-title.html', 'https://kinogoo.co:443/123-title.html',
                    'https://kinogoo.co/123-title.html#fragment']:
            with self.assertRaises(ValueError):
                kinogoo.page_id(url)

    def test_co_page_has_distinct_identity_and_player(self):
        self.assertNotEqual(kinogoo.title_identity(4040, 1), kinogoo.title_identity(4040, 1, 'kinogoo.co'))
        page = 'https://kinogoo.co/4040-title.html'
        frame = '<iframe src="https://api.atomics.ws/embed/kp/77"></iframe>'
        embed = kinogoo.player_url(frame, page)
        self.assertEqual(embed, 'https://api.atomics.ws/embed/kp/77')
        with self.assertRaises(ValueError):
            kinogoo.player_url(frame, 'https://kinogoo.fm/4040-title.html')
        with self.assertRaises(ValueError):
            kinogoo.player_url('<iframe src="https://api.atomics.ws.evil/embed/kp/77"></iframe>', page)
        snapshots = kinogoo.parse_episodes('seasons:[{"season":1,"episodes":[{"id":42,"episode":"1","hls":"x"}]}]', embed, 1)
        self.assertEqual(snapshots[0]['providers'][0]['embed_host'], 'api.atomics.ws')
        self.assertEqual(snapshots[0]['providers'][0]['provider_id'], 'kinogoo-atomics')

    def test_co_import_create_only_and_metadata(self):
        page = '''<h1>Example 1 сезон</h1><span itemprop="dateCreated">2026</span>
            <div class="pmovie-poster"><img src="https://kinogoo.co/poster.webp"></div>
            <div itemprop="description">Description</div>
            <iframe src="https://api.atomics.ws/embed/kp/77"></iframe>'''
        playlist = 'seasons:[{"season":1,"episodes":[{"id":42,"episode":"1","hls":"x"}]}]'
        with tempfile.TemporaryDirectory() as tmp, patch('kinogoo.requests.get') as get:
            get.side_effect = lambda url, **kwargs: Mock(status_code=200, text=playlist if 'atomics' in url else page)
            db = Path(tmp) / 'catalog.sqlite'
            result = kinogoo.import_title(db, 'https://kinogoo.co/4040-title.html', 1, create_only=True)
            con = server.connect(db)
            try:
                row = con.execute('select source_id, year, description from anime where id=?', (result['id'],)).fetchone()
                self.assertEqual(tuple(row), ('co:4040', '2026', 'Description'))
                with self.assertRaisesRegex(ValueError, 'already exists'):
                    kinogoo.import_title(db, 'https://kinogoo.co/4040-title.html', 1, create_only=True)
                self.assertEqual(con.execute('select count(*) from episodes').fetchone()[0], 1)
                con.execute("update anime set editorial_status='ready', release_text='23 ноября 2026' where id=?", (result['id'],))
                con.commit()
                kinogoo.import_title(db, 'https://kinogoo.co/4040-title.html', 1)
                self.assertEqual(con.execute('select release_text from anime where id=?', (result['id'],)).fetchone()[0],
                                 '23 ноября 2026')
            finally:
                con.close()

    def test_redirect_must_remain_on_same_exact_host_and_title(self):
        start = 'https://kinogoo.co/4040-title.html'
        for target in ('https://evil.kinogoo.co/4040-title.html', 'https://kinogoo.fm/4040-title.html',
                       'https://kinogoo.co/4041-other.html', 'http://kinogoo.co/4040-title.html'):
            with self.subTest(target=target), patch('kinogoo.requests.get') as get:
                get.return_value = Mock(status_code=302, headers={'Location': target})
                with self.assertRaises(ValueError):
                    kinogoo.fetch_page(start)
                self.assertEqual(get.call_count, 1)

    def test_strict_http_validation_rejects_subdomains_and_ports(self):
        with patch.object(http_safety, 'public_host_addresses'):
            self.assertTrue(http_safety._validate_http_url(
                'https://kinogoo.co/4040-title.html', allowed_hosts=('kinogoo.co',), exact_hosts=True))
            for url in ('https://sub.kinogoo.co/4040-title.html',
                        'https://kinogoo.co:443/4040-title.html',
                        'https://user@kinogoo.co/4040-title.html'):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    http_safety._validate_http_url(url, allowed_hosts=('kinogoo.co',), exact_hosts=True)

    def test_co_scanner_uses_exact_page_and_player_hosts(self):
        page = 'https://kinogoo.co/4040-title.html'
        embed = 'https://api.atomics.ws/embed/kp/77'
        playlist = 'seasons:[{"season":1,"episodes":[{"id":42,"episode":"1","hls":"x"}]}]'
        def read(url, host, **kwargs):
            self.assertTrue(kwargs['strict'])
            if url == page:
                self.assertEqual(host, 'kinogoo.co')
                return f'<iframe src="{embed}"></iframe>'
            self.assertEqual((url, host, kwargs['referer']), (embed, 'api.atomics.ws', page))
            return playlist
        with patch.object(catalog_scan, 'read_source', side_effect=read):
            kind, result = catalog_scan.collect_task({'anime_id': 900404001, 'source': 'kinogoo',
                                                       'url': page, 'season': 1})
        self.assertEqual(kind, 'results')
        self.assertEqual([x['episode']['number'] for x in result['episodes']], ['1'])

    def test_atomics_player_validation_is_exact(self):
        provider = {'provider_id': 'kinogoo-atomics', 'translation_id': 0,
                    'translation_title': 'Оригинал', 'embed_url': 'https://api.atomics.ws/embed/kp/77'}
        self.assertIsNotNone(animego_scans.validated_provider(provider, server.PLAYER_HOSTS))
        for url in ('https://sub.api.atomics.ws/embed/kp/77',
                    'https://api.atomics.ws.evil.test/embed/kp/77',
                    'https://user@api.atomics.ws/embed/kp/77',
                    'https://api.atomics.ws:443/embed/kp/77',
                    'https://api.atomics.ws/other/77'):
            with self.subTest(url=url):
                self.assertIsNone(animego_scans.validated_provider({**provider, 'embed_url': url}, server.PLAYER_HOSTS))

    def test_zero_numbered_extra_does_not_break_main_episodes(self):
        for zero in (0, "0"):
            episodes = [{"id": 10, "episode": zero, "hls": "x"},
                        {"id": 11, "episode": "1", "hls": "x"}]
            html = "seasons:" + json.dumps([{"season": 2, "episodes": episodes}])
            result = kinogoo.parse_episodes(html, "https://api.nextembed.ws/embed/kp/123", 2)
            self.assertEqual([x["episode"]["number"] for x in result], ["1"])
            with self.assertRaises(ValueError):
                kinogoo.parse_episodes("seasons:" + json.dumps([{"season": 2, "episodes": episodes[:1]}]),
                                      "https://api.nextembed.ws/embed/kp/123", 2)


class KinogooScanTest(unittest.TestCase):
    setUp = fixtures.AnimeGoScansTest.setUp
    tearDown = fixtures.AnimeGoScansTest.tearDown
    add_title = fixtures.AnimeGoScansTest.add_title
    create_job = fixtures.AnimeGoScansTest.create_job

    def test_scan_adds_and_replays_with_correct_source(self):
        self.add_title(30000123, source='kinogoo', status=None, episodes_text=None)
        con = server.connect(self.db_path)
        con.execute("update anime set url='https://kinogoo.fm/123-title.html' where id=30000123")
        con.commit()
        con.close()
        job = self.create_job()
        self.assertEqual(job['tasks'][0]['source'], 'kinogoo')
        episodes = kinogoo.parse_episodes('seasons:[{"season":1,"episodes":[{"id":12,"episode":"1","hls":"x"}]}]',
                                         'https://api.nextembed.ws/embed/kp/123', 1)
        body = {'anime_id': 30000123, 'episodes': episodes, 'detail_html': '<h1>Wrong AnimeGO parser</h1>'}
        result = animego_scans.submit_scan_result(self.db_path, job['job']['id'], job['token'], body, server.PLAYER_HOSTS)
        self.assertEqual(result['result']['new_episode_count'], 1)
        result = animego_scans.submit_scan_result(self.db_path, job['job']['id'], job['token'], body, server.PLAYER_HOSTS)
        self.assertEqual(result['result']['status'], 'already_processed')
        con = server.connect(self.db_path)
        try:
            self.assertEqual(con.execute('select source from content_update_events').fetchone()[0], 'kinogoo')
            self.assertNotEqual(con.execute('select title from anime').fetchone()[0], 'Wrong AnimeGO parser')
        finally:
            con.close()

    def test_co_scan_accepts_only_its_assigned_player(self):
        anime_id = 900404001
        self.add_title(anime_id, source='kinogoo', status=None, episodes_text=None)
        con = server.connect(self.db_path)
        con.execute("update anime set url='https://kinogoo.co/4040-title.html' where id=?", (anime_id,))
        con.commit()
        con.close()
        job = self.create_job()
        playlist = 'seasons:[{"season":1,"episodes":[{"id":12,"episode":"1","hls":"x"}]}]'
        wrong = kinogoo.parse_episodes(playlist, 'https://api.nextembed.ws/embed/kp/123', 1)
        with self.assertRaisesRegex(ValueError, 'player host'):
            animego_scans.submit_scan_result(self.db_path, job['job']['id'], job['token'],
                                             {'anime_id': anime_id, 'episodes': wrong}, server.PLAYER_HOSTS)
        correct = kinogoo.parse_episodes(playlist, 'https://api.atomics.ws/embed/kp/123', 1)
        result = animego_scans.submit_scan_result(self.db_path, job['job']['id'], job['token'],
                                                  {'anime_id': anime_id, 'episodes': correct}, server.PLAYER_HOSTS)
        self.assertEqual(result['result']['new_episode_count'], 1)
