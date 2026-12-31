import base64
import datetime as dt
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask, Response
from werkzeug.exceptions import BadGateway

from client import Channel, Programme
from magiogo import ApiCooldownError, MagioGo, MagioGoException
from xtream import Xtream, init_xtream


class XtreamTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        env = patch.dict(os.environ, XTREAM_USERNAME='iptv', XTREAM_PASSWORD='local-secret', XTREAM_PUBLIC_URL='https://iptv.test:5678')
        env.start()
        self.addCleanup(env.stop)
        self.magio = MagioGo(self.directory.name, 'cloud-account', 'cloud-secret')
        self.context = ['cloud-account', 'OTT_STB', 'Magio IPTV Server', 'p2']
        channel = Channel()
        channel.id, channel.name, channel.logo, channel.archive_days = '4099', 'Jednotka HD', 'https://image.test/logo.png', 7
        self.magio.channels = Mock(return_value=[channel])
        self.magio.channel_epg = Mock(return_value=[])
        self.magio.guide_window = self.magio.channel_epg
        self.app = Flask(__name__)
        self.service = init_xtream(self.app, self.magio, self.directory.name, self.context)
        self.client = self.app.test_client()
        self.query = {'username': 'iptv', 'password': 'local-secret'}
        self.now = dt.datetime.now(dt.UTC).replace(second=0, microsecond=0)

    def programme(self, offset=-120, minutes=60, schedule='12345678901'):
        programme = Programme()
        programme.title, programme.description = 'Správy – Život', 'Čerstvé správy zo Slovenska.'
        programme.start_time = (self.now + dt.timedelta(minutes=offset)).replace(tzinfo=None)
        programme.end_time = programme.start_time + dt.timedelta(minutes=minutes)
        if schedule:
            programme.metadata['schedule_id'] = schedule
        return programme

    def api(self, action='', **params):
        return self.client.get('/player_api.php', query_string=dict(self.query, action=action, **params))

    def test_disabled_and_unauthorized_endpoints_never_contact_magio(self):
        paths = ['/player_api.php', '/get.php', '/xmltv.php', '/streaming/timeshift.php', '/live/iptv/wrong/4099.mpd']
        for path in paths:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        with patch.dict(os.environ, XTREAM_PASSWORD=''):
            self.assertEqual(self.api().status_code, 404)
        self.magio.channels.assert_not_called()
        self.magio.channel_epg.assert_not_called()

    def test_account_info_uses_local_credentials_and_correct_public_address(self):
        response = self.api()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['user_info']['auth'], 1)
        self.assertEqual(response.json['user_info']['allowed_output_formats'], ['mpd', 'ts'])
        self.assertEqual(response.json['server_info']['url'], 'iptv.test')
        self.assertEqual(response.json['server_info']['port'], '5678')
        self.assertEqual(response.json['server_info']['timezone'], 'UTC')
        self.assertNotIn('cloud-secret', response.get_data(as_text=True))
        self.magio.channels.assert_not_called()

    def test_channels_are_cached_persisted_and_scoped_to_the_account(self):
        first = self.api('get_live_streams')
        self.assertEqual(first.json[0]['stream_id'], 4099)
        self.assertEqual(first.json[0]['tv_archive'], 1)
        self.assertEqual(first.json[0]['tv_archive_duration'], 7)
        self.assertEqual(first.json[0]['container_extension'], 'mpd')
        self.api('get_live_streams')
        self.magio.channels.assert_called_once_with(max_wait=5)
        self.assertEqual(Xtream(self.magio, self.directory.name, self.context).channels(), self.service.channels())
        self.assertEqual(Xtream(self.magio, self.directory.name, ['different-account']).data['channels'], [])
        self.assertEqual(self.api('get_live_streams', category_id='999').json, [])
        self.assertEqual(self.api('get_live_categories').json, [{'category_id': '0', 'category_name': 'Magio GO', 'parent_id': 0}])
        self.assertEqual(self.api('get_vod_streams').json, [])
        if os.name == 'posix':
            self.assertEqual(self.service.path.stat().st_mode & 0o777, 0o600)

    def test_channels_carry_magio_categories(self):
        channels = []
        for id_, name, category_id, category in [('4099', 'Jednotka HD', '1', 'Všeobecné'),
                                                 ('4559', 'Šport HD', '5', 'Športové'),
                                                 ('4146', 'Dvojka HD', '1', 'Všeobecné')]:
            channel = Channel()
            channel.id, channel.name, channel.category_id, channel.category = id_, name, category_id, category
            channels.append(channel)
        self.magio.channels.return_value = channels
        self.assertEqual(self.api('get_live_categories').json,
                         [{'category_id': '1', 'category_name': 'Všeobecné', 'parent_id': 0},
                          {'category_id': '5', 'category_name': 'Športové', 'parent_id': 0}])
        streams = self.api('get_live_streams').json
        self.assertEqual([(s['stream_id'], s['category_id']) for s in streams], [(4099, '1'), (4559, '5'), (4146, '1')])
        self.assertEqual([s['stream_id'] for s in self.api('get_live_streams', category_id='1').json], [4099, 4146])
        playlist = self.client.get('/get.php', query_string=self.query).get_data(as_text=True)
        self.assertIn('group-title="Športové",Šport HD', playlist)

    def test_old_channel_cache_without_categories_is_refreshed(self):
        self.service.data['channels'] = [dict(id='4099', name='Jednotka HD', logo='', archive_days=7)]
        self.service.data['updated'] = time.time()
        self.assertEqual(self.service.channels()[0]['category_id'], '0')
        self.magio.channels.assert_called_once_with(max_wait=5)

    def test_channel_categories_from_magio(self):
        magio = MagioGo(self.directory.name, 'cloud-account', 'cloud-secret')
        magio._auth_headers = Mock(return_value={})
        magio._get = Mock(return_value={'categories': [
            {'id': 1, 'name': 'Všeobecné', 'channels': [{'channelId': 4099}, {'channelId': 4146}]},
            {'id': 5, 'name': 'Športové', 'channels': [{'channelId': 4559}, {'channelId': 4099}]}]})
        self.assertEqual(magio.channel_categories(),
                         {'4099': ('1', 'Všeobecné'), '4146': ('1', 'Všeobecné'), '4559': ('5', 'Športové')})
        magio._get.side_effect = MagioGoException('ERR', 'down')
        self.assertEqual(magio.channel_categories(), {})

    def test_catchup_table_has_only_finished_available_airings_and_base64_utf8(self):
        past = self.programme()
        self.magio.channel_epg.return_value = [self.programme(-8 * 1440), past, self.programme(-180, schedule=None),
                                             self.programme(-10), self.programme(120)]
        response = self.api('get_simple_data_table', stream_id='4099')
        rows = response.json['epg_listings']
        self.assertEqual([(r['has_archive'], r['now_playing']) for r in rows], [(1, 0), (0, 1), (0, 0)])
        self.assertEqual(base64.b64decode(rows[0]['title']).decode(), past.title)
        self.assertEqual(base64.b64decode(rows[0]['description']).decode(), past.description)
        self.assertEqual(rows[0]['has_archive'], 1)
        self.assertEqual(rows[0]['now_playing'], 0)
        self.assertLess(int(rows[0]['id']), 2**31)
        self.assertEqual(int(rows[0]['start_timestamp']), int(past.start_time.replace(tzinfo=dt.UTC).timestamp()))
        self.assertNotIn('12345678901', json.dumps(rows))
        self.api('get_simple_data_table', stream_id='4099')
        self.magio.channel_epg.assert_called_once()
        restored = Xtream(self.magio, self.directory.name, self.context)
        self.assertEqual(restored.programmes(restored.channel('4099')), self.service.programmes(self.service.channel('4099')))
        self.magio.channel_epg.assert_called_once()

    def test_epg_refresh_writes_only_its_own_channel_file(self):
        self.magio.channel_epg.return_value = [self.programme()]
        self.api('get_simple_data_table', stream_id='4099')
        self.assertNotIn('epg', json.loads(self.service.path.read_text()))
        epg_file = Path(self.directory.name) / 'xtream-epg' / '4099.json'
        self.assertEqual(len(json.loads(epg_file.read_text())['programmes']), 1)
        if os.name == 'posix':
            self.assertEqual(epg_file.stat().st_mode & 0o777, 0o600)
        Xtream(self.magio, self.directory.name, ['different-account']).programmes(dict(id='4099', archive_days=7))
        self.assertEqual(self.magio.channel_epg.call_count, 2)

    def test_programmes_in_an_old_single_file_cache_are_dropped(self):
        self.service.channel('4099')
        old = json.loads(self.service.path.read_text())
        old['epg'] = {'4099': {'at': time.time(), 'programmes': []}}
        self.service.path.write_text(json.dumps(old))
        restored = Xtream(self.magio, self.directory.name, self.context)
        self.assertEqual(restored.data['epg'], {})
        self.assertEqual(restored.channels(), self.service.channels())

    def test_short_epg_is_current_and_future_and_limits_are_validated(self):
        self.assertEqual(self.api('get_short_epg', stream_id='4099', limit='bad').status_code, 400)
        self.magio.channel_epg.assert_not_called()
        self.magio.channel_epg.return_value = [self.programme(), self.programme(-10), self.programme(120)]
        response = self.api('get_short_epg', stream_id='4099', limit='1')
        self.assertEqual(len(response.json['epg_listings']), 1)
        self.assertEqual(response.json['epg_listings'][0]['now_playing'], 1)
        self.assertEqual(response.json['epg_listings'][0]['has_archive'], 0)
        self.assertEqual(self.api('get_short_epg', stream_id='4099', limit='bad').status_code, 400)

    def test_archive_metadata_survives_cache_and_api_without_exposing_schedule_id(self):
        programme = self.programme()
        programme.metadata.update(media_type='episode', series_name='Kosti', episode_title='Pilot')
        programme.description = 'Pilot\nSamotný popis epizódy.'
        programme.year, programme.seasonNo, programme.episodeNo = 2005, 1, 1
        programme.poster, programme.thumbnail = 'https://image.test/poster.jpg', 'https://image.test/still.jpg'
        programme.genres, programme.actors, programme.directors = ['Krimi'], ['Herec'], ['Režisér']
        self.magio.channel_epg.return_value = [programme]
        response = self.api('get_simple_data_table', stream_id='4099')
        self.assertEqual(base64.b64decode(response.json['epg_listings'][0]['description']).decode(), 'Samotný popis epizódy.')
        metadata = response.json['epg_listings'][0]['programme_metadata']
        self.assertEqual((metadata['type'], metadata['series_name'], metadata['season'], metadata['episode']),
                         ('episode', 'Kosti', 1, 1))
        self.assertEqual(metadata['poster'], programme.poster)
        self.assertEqual(metadata['actors'], ['Herec'])
        self.assertNotIn('12345678901', json.dumps(metadata))
        restored = Xtream(self.magio, self.directory.name, self.context)
        self.assertEqual(restored.programmes(restored.channel('4099'))[0]['metadata'], metadata)
        self.assertEqual(restored.programmes(restored.channel('4099'))[0]['description'], 'Samotný popis epizódy.')

    def test_old_epg_cache_without_metadata_remains_readable(self):
        self.service.channel('4099')
        self.service.data['epg']['4099'] = {'at': time.time(), 'programmes': [{
            'id': 1, 'schedule_id': 'private', 'title': 'Movie', 'description': '',
            'start': int(self.now.timestamp())-7200, 'end': int(self.now.timestamp())-3600}]}
        self.assertEqual(self.api('get_simple_data_table', stream_id='4099').json['epg_listings'][0]['programme_metadata'], None)
        self.magio.channel_epg.assert_not_called()

    def test_archive_uses_schedule_id_and_a_separate_proxy_cache_key(self):
        programme = self.programme()
        self.magio.channel_epg.return_value = [programme]
        self.magio.programme_stream_info = Mock()
        start = programme.start_time.strftime('%Y-%m-%d:%H-%M')
        def manifest(source, url, key):
            source()
            self.assertEqual(url, 'https://iptv.test:5678')
            self.assertEqual(key, 'archive:4099:12345678901')
            return Response('<MPD/>', mimetype='application/dash+xml')
        with patch('xtream.proxy_manifest', side_effect=manifest):
            response = self.client.get('/streaming/timeshift.php', query_string=dict(self.query, stream='4099', start=start, duration='60'))
            self.assertEqual(response.mimetype, 'application/dash+xml')
            self.assertEqual(response.status_code, 200)
            response = self.client.get(f'/timeshift/iptv/local-secret/60/{start}/4099.mpd')
            self.assertEqual(response.status_code, 200)
            response = self.client.get(f'/timeshift/iptv/local-secret/60/{start}/4099.ts')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'application/dash+xml')
        self.assertEqual(self.magio.programme_stream_info.call_count, 3)
        self.magio.programme_stream_info.assert_called_with('12345678901')

    def test_invalid_future_expired_and_partial_archive_requests_are_rejected(self):
        self.magio.channel_epg.return_value = [self.programme(), self.programme(120)]
        start = self.programme().start_time.strftime('%Y-%m-%d:%H-%M')
        self.assertEqual(self.client.get('/streaming/timeshift.php', query_string=dict(self.query, stream='4099', start=start, duration='5')).status_code, 416)
        for start, duration, code in [('bad', '60', 400), (start, 'bad', 400), (start, '1441', 400),
                                      (self.programme(120).start_time.strftime('%Y-%m-%d:%H-%M'), '60', 404),
                                      ((self.now - dt.timedelta(days=9)).strftime('%Y-%m-%d:%H-%M'), '60', 404)]:
            response = self.client.get('/streaming/timeshift.php', query_string=dict(self.query, stream='4099', start=start, duration=duration))
            self.assertEqual(response.status_code, code)
        self.assertEqual(self.api('get_simple_data_table', stream_id='999').status_code, 404)

    def test_concurrent_epg_requests_share_one_upstream_fetch(self):
        channel = self.service.channel('4099')
        def fetch(*args):
            time.sleep(.05)
            return [self.programme()]
        self.magio.channel_epg.side_effect = fetch
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.service.programmes(channel), range(8)))
        self.magio.channel_epg.assert_called_once()
        self.assertTrue(all(result == results[0] for result in results))

    def test_stale_epg_survives_cooldown_and_restart_then_refreshes_after_retry(self):
        self.magio.channel_epg.return_value = [self.programme(), self.programme(-8 * 1440)]
        self.assertEqual(len(self.api('get_simple_data_table', stream_id='4099').json['epg_listings']), 1)
        self.service.data['epg']['4099']['at'] = time.time() - 3600
        self.magio.channel_epg.side_effect = ApiCooldownError(60)
        for _ in range(3):
            response = self.api('get_simple_data_table', stream_id='4099')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json['epg_listings']), 1)
        self.assertEqual(self.magio.channel_epg.call_count, 2)
        restored = Xtream(self.magio, self.directory.name, self.context)
        self.assertEqual(len(restored.programmes(restored.channel('4099'))), 2)
        self.assertEqual(self.magio.channel_epg.call_count, 2)
        retry_at = self.service.data['epg']['4099']['retry_at']
        self.magio.channel_epg.side_effect = None
        updated = self.programme()
        updated.title = 'Obnovené EPG'
        self.magio.channel_epg.return_value = [updated]
        with patch('xtream.time.time', return_value=retry_at + 1):
            response = self.api('get_simple_data_table', stream_id='4099')
        self.assertEqual(base64.b64decode(response.json['epg_listings'][0]['title']).decode(), updated.title)
        self.assertEqual(self.magio.channel_epg.call_count, 3)
        self.assertNotIn('retry_at', self.service.data['epg']['4099'])

    def test_unavailable_epg_without_a_recent_cache_still_returns_retry_after(self):
        self.magio.channel_epg.side_effect = ApiCooldownError(60)
        response = self.api('get_simple_data_table', stream_id='4099')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers['Retry-After'], '60')
        self.magio.channel_epg.side_effect = None
        self.magio.channel_epg.return_value = [self.programme()]
        self.api('get_simple_data_table', stream_id='4099')
        self.service.data['epg']['4099'].update(at=time.time() - 25 * 3600, retry_at=time.time() + 3600)
        self.magio.channel_epg.side_effect = ApiCooldownError(60)
        self.assertEqual(self.api('get_simple_data_table', stream_id='4099').status_code, 503)

    def test_cooldown_is_retryable_without_exposing_upstream_details(self):
        self.magio.channels.side_effect = ApiCooldownError(60)
        response = self.api('get_live_streams')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers['Retry-After'], '60')
        self.assertNotIn('cloud-', response.get_data(as_text=True))

    def test_catchup_of_programme_on_air_plays_live(self):
        now = time.time()
        start = dt.datetime.fromtimestamp(now - 600, dt.UTC).replace(second=0, microsecond=0)
        row = {'start': start.timestamp(), 'end': start.timestamp() + 3600, 'schedule_id': '9', 'title': 'Now',
               'description': '', 'id': '9'}
        with patch.object(self.service, 'programmes', return_value=[row]),                 patch.object(self.service, 'channel', return_value={'id': '4099', 'archive_days': 7}),                 patch('xtream.proxy_manifest', return_value=Response('<MPD/>', mimetype='application/dash+xml')) as manifest:
            response = self.client.get(f"/timeshift/iptv/local-secret/60/{start.strftime('%Y-%m-%d:%H-%M')}/4099.ts")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(manifest.call_args.args[2], 'startover:4099:9')
        with patch.object(self.magio, 'programme_stream_info', side_effect=RuntimeError()), \
                patch.object(self.magio, 'channel_stream_info') as live:
            manifest.call_args.args[0]()
        live.assert_called_with('4099')
        with patch.object(self.service, 'programmes', return_value=[row]), \
                patch.object(self.service, 'channel', return_value={'id': '4099', 'archive_days': 7}), \
                patch('xtream.proxy_manifest', side_effect=[BadGateway(), Response('<MPD/>', mimetype='application/dash+xml')]) as manifest:
            response = self.client.get(f"/timeshift/iptv/local-secret/60/{start.strftime('%Y-%m-%d:%H-%M')}/4099.ts")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(manifest.call_args.args[2], '4099')

    def test_live_alias_playlist_and_unsupported_output(self):
        with patch('xtream.proxy_manifest', return_value=Response('<MPD/>', mimetype='application/dash+xml')) as manifest:
            self.assertEqual(self.client.get('/iptv/local-secret/4099').status_code, 200)
            self.assertEqual(self.client.get('/live/iptv/local-secret/4099.mpd').status_code, 200)
            self.assertEqual(self.client.get('/live/iptv/local-secret/4099.ts').status_code, 200)
            self.assertEqual(manifest.call_args.args[2], '4099')
        with patch('xtream.proxy_hls_master', return_value=Response('#EXTM3U\n', mimetype='application/vnd.apple.mpegurl')) as hls_mock:
            self.assertEqual(self.client.get('/live/iptv/local-secret/4099.m3u8').status_code, 200)
            self.assertEqual(hls_mock.call_args.args[2], '4099')
        opt = self.client.options('/live/iptv/local-secret/4099.m3u8')
        self.assertEqual(opt.status_code, 204)
        self.assertIn('Access-Control-Allow-Origin', opt.headers)
        playlist = self.client.get('/get.php', query_string=self.query)
        self.assertIn('/live/iptv/local-secret/4099.mpd', playlist.get_data(as_text=True))
        all_playlist = self.client.get('/get.php', query_string=dict(self.query, quality='all'))
        self.assertEqual(all_playlist.status_code, 200)
        all_txt = all_playlist.get_data(as_text=True)
        self.assertIn('/live/iptv/local-secret/4099.mpd', all_txt)
        self.assertNotIn('?quality=', all_txt)
        best_playlist = self.client.get('/get.php', query_string=dict(self.query, quality='best'))
        self.assertEqual(best_playlist.status_code, 200)
        self.assertIn('/live/iptv/local-secret/4099.mpd?quality=best', best_playlist.get_data(as_text=True))
        hls_playlist = self.client.get('/get.php', query_string=dict(self.query, output='m3u8'))
        self.assertEqual(hls_playlist.status_code, 200)
        self.assertIn('/live/iptv/local-secret/4099.m3u8', hls_playlist.get_data(as_text=True))
        hls_best_playlist = self.client.get('/get.php', query_string=dict(self.query, output='m3u8', quality='best'))
        self.assertEqual(hls_best_playlist.status_code, 200)
        self.assertIn('/live/iptv/local-secret/4099.m3u8?quality=best', hls_best_playlist.get_data(as_text=True))
        bad_quality = self.client.get('/get.php', query_string=dict(self.query, quality='invalid'))
        self.assertEqual(bad_quality.status_code, 400)
        self.assertEqual(bad_quality.get_json()['error'], 'invalid_quality')
        self.assertEqual(self.client.get('/live/iptv/local-secret/4099.mkv').status_code, 415)
        self.assertEqual(self.client.get('/get.php', query_string=dict(self.query, output='ts')).status_code, 400)



    def _make_airing(self, channel_id, schedule_id, title, start_offset_min, duration_min,
                     mscname='MSEPGC_MV', year='2024', episode_id=None, poster='https://image.test/p_VERT.jpg',
                     thumb='https://image.test/t.jpg', description='Popis filmu'):
        start = self.now + dt.timedelta(minutes=start_offset_min)
        end = start + dt.timedelta(minutes=duration_min)
        return {
            'channel': {'id': int(channel_id)},
            'scheduleId': schedule_id,
            'startTimeUTC': int(start.timestamp() * 1000),
            'endTimeUTC': int(end.timestamp() * 1000),
            'duration': duration_min * 60,
            'program': {
                'programId': schedule_id,
                'title': title,
                'originalTitle': title + ' Orig',
                'episodeTitle': '',
                'description': description,
                'programValue': {
                    'episodeId': episode_id,
                    'seasonNumber': None,
                    'creationYear': year,
                    'seriesId': 's1' if episode_id is not None else None,
                },
                'images': [thumb, poster] if poster else [thumb],
                'programRole': {'directors': [{'fullName': 'Reziser'}], 'actors': [{'fullName': 'Herec'}]},
                'programCategory': {'mscname': mscname, 'subCategories': [{'desc': 'Drama'}]},
            },
        }

    def test_archive_movies_exposed_as_xtream_vod(self):
        ch1 = Channel()
        ch1.id, ch1.name, ch1.logo, ch1.archive_days = '4099', 'Jednotka HD', 'https://image.test/1.png', 7
        ch2 = Channel()
        ch2.id, ch2.name, ch2.logo, ch2.archive_days = '4146', 'Dvojka HD', 'https://image.test/2.png', 7
        self.magio.channels.return_value = [ch1, ch2]
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        self.magio._epg_days = {today: (time.monotonic(), [
            self._make_airing('4099', 10000000001, 'Dup Film', -300, 90, year='2022'),
            self._make_airing('4146', 10000000002, 'Dup Film', -120, 90, year='2022'),
            self._make_airing('4099', 10000000003, 'Live Film', -30, 90, year='2024'),
            self._make_airing('4099', 10000000004, 'Old Film', -8 * 24 * 60, 90, year='2020'),
            self._make_airing('4099', 10000000005, 'Serial Ep', -240, 45, mscname='MSEPGC_Series', episode_id='3'),
        ])}

        with patch('xtream._offpeak_score', return_value=0):
            cats = self.api('get_vod_categories')
        self.assertEqual(cats.status_code, 200)
        self.assertEqual(cats.json, [{'category_id': '4146', 'category_name': 'Dvojka HD', 'parent_id': 0}])

        streams = self.api('get_vod_streams')
        self.assertEqual(streams.status_code, 200)
        self.assertEqual(len(streams.json), 1)
        item = streams.json[0]
        self.assertEqual(item['name'], 'Dup Film (2022)')
        self.assertEqual(item['category_id'], '4146')
        self.assertEqual(item['container_extension'], 'm3u8')
        self.assertTrue(0 < item['stream_id'] <= 0x7FFFFFFF)
        self.assertEqual(self.api('get_vod_streams', category_id='4099').json, [])
        self.assertEqual(len(self.api('get_vod_streams', category_id='4146').json), 1)

        info = self.api('get_vod_info', vod_id=item['stream_id'])
        self.assertEqual(info.status_code, 200)
        self.assertEqual(info.json['info']['name'], 'Dup Film')
        self.assertEqual(info.json['info']['o_name'], 'Dup Film Orig')
        self.assertEqual(info.json['info']['director'], 'Reziser')
        self.assertEqual(info.json['info']['cast'], 'Herec')
        self.assertEqual(info.json['info']['genre'], 'Drama')
        self.assertEqual(info.json['info']['releasedate'], '2022')
        self.assertEqual(info.json['info']['duration'], '01:30:00')
        self.assertEqual(info.json['movie_data']['container_extension'], 'm3u8')
        self.assertEqual(self.api('get_vod_info', vod_id=999999).json, {})

        with patch.dict(os.environ, MAGIO_XTREAM_ARCHIVE_VOD='0'):
            self.assertEqual(self.api('get_vod_categories').json, [])
            self.assertEqual(self.api('get_vod_streams').json, [])

    def test_movie_id_survives_a_repeat_replacing_the_airing(self):
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        airings = [self._make_airing('4099', 1, 'Film', -3000, 90, year='2022')]
        self.magio._epg_days = {today: (time.monotonic(), airings)}
        with patch('xtream._offpeak_score', return_value=0):
            before = self.service.vod_movies()[0]
            airings.append(self._make_airing('4099', 2, 'Film', -120, 90, year='2022'))
            self.service._vod_cache['at'] = 1.0
            after = self.service.vod_movie(before['stream_id'])
        self.assertEqual((before['schedule_id'], after['schedule_id']), ('1', '2'))

    def test_movie_vod_routes_proxy_hls_and_dash_and_reject_unknown(self):
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        self.magio._epg_days = {today: (time.monotonic(), [
            self._make_airing('4099', 20000000001, 'Test Movie', -180, 90, year='2023'),
        ])}
        self.magio.programme_stream_info = Mock(return_value='stream-info')
        vod_id = self.api('get_vod_streams').json[0]['stream_id']

        with patch('xtream.proxy_hls_master', return_value=Response('#EXTM3U\n', mimetype='application/vnd.apple.mpegurl')) as hls_mock:
            resp = self.client.get(f'/movie/iptv/local-secret/{vod_id}.m3u8')
            self.assertEqual(resp.status_code, 200)
            hls_mock.assert_called_once()
            factory, pub_url, session_key = hls_mock.call_args.args
            self.assertEqual(session_key, 'archive:4099:20000000001')
            self.assertEqual(factory(), 'stream-info')
            self.magio.programme_stream_info.assert_called_once_with('20000000001')

        opt = self.client.options(f'/movie/iptv/local-secret/{vod_id}.m3u8')
        self.assertEqual(opt.status_code, 204)
        self.assertIn('Access-Control-Allow-Origin', opt.headers)

        with patch('xtream.proxy_manifest', return_value=Response('<MPD/>', mimetype='application/dash+xml')) as mpd_mock:
            resp = self.client.get(f'/movie/iptv/local-secret/{vod_id}.mpd')
            self.assertEqual(resp.status_code, 200)
            mpd_mock.assert_called_once()

        self.assertEqual(self.client.get('/movie/iptv/local-secret/123456.m3u8').status_code, 404)
        self.assertEqual(self.client.get(f'/movie/iptv/local-secret/{vod_id}.mkv').status_code, 415)
        self.assertEqual(self.client.get(f'/movie/iptv/wrong/{vod_id}.m3u8').status_code, 401)


    def test_archive_movies_filters_series_id_and_short_spots_and_prefers_offpeak(self):
        ch1 = Channel()
        ch1.id, ch1.name, ch1.logo, ch1.archive_days = '4099', 'Jednotka HD', 'https://image.test/1.png', 7
        self.magio.channels.return_value = [ch1]
        base_day = self.now.replace(hour=12, minute=0, second=0, microsecond=0) - dt.timedelta(days=2)

        def make_at(schedule_id, title, start_dt, dur_min, mscname='EPG_CATEGORIES_V2_ID.10',
                    year='2022', series_id=None, episode_id=None):
            end_dt = start_dt + dt.timedelta(minutes=dur_min)
            return {
                'channel': {'id': 4099},
                'scheduleId': schedule_id,
                'startTimeUTC': int(start_dt.timestamp() * 1000),
                'endTimeUTC': int(end_dt.timestamp() * 1000),
                'duration': dur_min * 60,
                'program': {
                    'programId': schedule_id,
                    'title': title,
                    'originalTitle': title,
                    'episodeTitle': '',
                    'description': '',
                    'programValue': {
                        'episodeId': episode_id,
                        'seasonNumber': None,
                        'creationYear': year,
                        'seriesId': series_id,
                    },
                    'images': [],
                    'programRole': {'directors': [], 'actors': []},
                    'programCategory': {'mscname': mscname, 'subCategories': []},
                },
            }

        today = base_day.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        night_start = base_day.replace(hour=23, minute=0) - dt.timedelta(days=1)
        prime_start = base_day.replace(hour=19, minute=0)
        self.magio._epg_days = {today: (time.monotonic(), [
            # Series whose second airing is missing episodeId -> both must be excluded via seriesId
            make_at(30001, 'Doktor z hor', base_day.replace(hour=10), 50, series_id='777', episode_id='5'),
            make_at(30002, 'Doktor z hor', base_day.replace(hour=11), 50, series_id='777', episode_id=None),
            # Short spot (6m) -> excluded; 10m special -> kept
            make_at(30003, 'Informacie pre tipujucich', base_day.replace(hour=12), 6, mscname='EPG_CATEGORIES_V2_ID.10'),
            make_at(30004, 'Kocur special', base_day.replace(hour=12, minute=10), 10, mscname='EPG_CATEGORIES_V2_ID.14', year='2012'),
            # Same movie aired prime-time (newer) vs night (off-peak) -> must prefer night airing
            make_at(30005, 'Night Pref Film', night_start, 90, mscname='MSEPGC_MV', year='2021', series_id='900'),
            make_at(30006, 'Night Pref Film', prime_start, 90, mscname='MSEPGC_MV', year='2021', series_id='900'),
            # Adjacent programmes around 30006 / 30005 for stitching
            make_at(30007, 'Before Night', night_start - dt.timedelta(minutes=30), 30, mscname='EPG_CATEGORIES_V2_ID.31'),
            make_at(30008, 'After Night', night_start + dt.timedelta(minutes=90), 30, mscname='EPG_CATEGORIES_V2_ID.31'),
        ])}

        movies = self.service.vod_movies()
        titles = [m['title'] for m in movies]
        self.assertIn('Kocur special', titles)
        self.assertIn('Night Pref Film', titles)
        self.assertNotIn('Doktor z hor', titles)
        self.assertNotIn('Informacie pre tipujucich', titles)

        chosen = next(m for m in movies if m['title'] == 'Night Pref Film')
        self.assertEqual(chosen['schedule_id'], '30005')
        self.assertEqual(chosen['prev_schedule_id'], '30007')
        self.assertEqual(chosen['next_schedule_id'], '30008')

        # When prev/next exist, .m3u8 route must use proxy_hls_stitched_master
        with patch('xtream.proxy_hls_stitched_master', return_value=Response('#EXTM3U\n', mimetype='application/vnd.apple.mpegurl')) as smock:
            resp = self.client.get(f"/movie/iptv/local-secret/{chosen['stream_id']}.m3u8")
            self.assertEqual(resp.status_code, 200)
            smock.assert_called_once()
            parts_spec = smock.call_args.args[0]
            self.assertEqual([p[0] for p in parts_spec], ['prev', 'main', 'next'])
            self.assertEqual([p[2] for p in parts_spec], ['tail', 'full', 'head'])

    def test_archive_movies_chains_multiple_short_neighbours_for_preroll_and_postroll(self):
        ch1 = Channel()
        ch1.id, ch1.name, ch1.logo, ch1.archive_days = '4099', 'Jednotka HD', 'https://image.test/1.png', 7
        self.magio.channels.return_value = [ch1]
        base_day = self.now.replace(hour=12, minute=0, second=0, microsecond=0) - dt.timedelta(days=2)
        movie_start = base_day.replace(hour=22, minute=15)

        def make_at(schedule_id, title, start_dt, minutes, mscname, year=None):
            end_dt = start_dt + dt.timedelta(minutes=minutes)
            return {
                'channel': {'id': 4099},
                'scheduleId': schedule_id,
                'startTimeUTC': int(start_dt.timestamp() * 1000),
                'endTimeUTC': int(end_dt.timestamp() * 1000),
                'duration': minutes * 60,
                'program': {
                    'programId': schedule_id,
                    'title': title,
                    'originalTitle': title,
                    'episodeTitle': '',
                    'description': '',
                    'programValue': {
                        'episodeId': None,
                        'seasonNumber': None,
                        'creationYear': year,
                        'seriesId': None,
                    },
                    'images': [],
                    'programRole': {'directors': [], 'actors': []},
                    'programCategory': {'mscname': mscname, 'subCategories': []},
                },
            }

        today = base_day.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        self.magio._epg_days = {today: (time.monotonic(), [
            # 30m earlier prev + 2m immediate prev (default preroll=300s -> tail 180s + full 120s)
            make_at(40001, 'Earlier Prev', movie_start - dt.timedelta(minutes=32), 30, 'EPG_CATEGORIES_V2_ID.31'),
            make_at(40002, 'Short Prev', movie_start - dt.timedelta(minutes=2), 2, 'EPG_CATEGORIES_V2_ID.31'),
            make_at(40003, 'Marecku Test', movie_start, 85, 'MSEPGC_MV', year='1976'),
            # 5m immediate next (Hymna SR) + 50m after that (Spravy N) (default postroll=900s -> full 300s + head 600s)
            make_at(40004, 'Hymna SR', movie_start + dt.timedelta(minutes=85), 5, 'EPG_CATEGORIES_V2_ID.31'),
            make_at(40005, 'Spravy N', movie_start + dt.timedelta(minutes=90), 50, 'EPG_CATEGORIES_V2_ID.31'),
        ])}

        movie = next(m for m in self.service.vod_movies() if m['title'] == 'Marecku Test')
        self.assertEqual(movie['prev_schedule_ids'], [('40001', 1800), ('40002', 120)])
        self.assertEqual(movie['next_schedule_ids'], [('40004', 300), ('40005', 3000)])
        self.assertEqual(movie['prev_schedule_id'], '40002')
        self.assertEqual(movie['next_schedule_id'], '40004')

        seen_sids = []
        self.magio.programme_stream_info = lambda sid: seen_sids.append(sid)

        with patch('xtream.proxy_hls_stitched_master', return_value=Response('#EXTM3U\n', mimetype='application/vnd.apple.mpegurl')) as smock:
            resp = self.client.get(f"/movie/iptv/local-secret/{movie['stream_id']}.m3u8")
            self.assertEqual(resp.status_code, 200)
            parts_spec = smock.call_args.args[0]
            self.assertEqual(
                [(p[0], p[2], p[3]) for p in parts_spec],
                [
                    ('prev', 'tail', 180),
                    ('prev', 'full', 0),
                    ('main', 'full', 0),
                    ('next', 'full', 0),
                    ('next', 'head', 600),
                ],
            )
            for _, factory, _, _ in parts_spec:
                factory()
            self.assertEqual(seen_sids, ['40001', '40002', '40003', '40004', '40005'])


    def _make_series_airing(self, channel_id, schedule_id, title, start_offset_min, duration_min,
                            episode_id, season_number=None, episode_title='', series_id='s100',
                            mscname='MSEPGC_Series', year='2024'):
        airing = self._make_airing(
            channel_id, schedule_id, title, start_offset_min, duration_min,
            mscname=mscname, year=year, episode_id=str(episode_id),
        )
        airing['program']['programValue']['seasonNumber'] = season_number
        airing['program']['programValue']['seriesId'] = series_id
        airing['program']['episodeTitle'] = episode_title
        return airing

    def test_archive_series_exposed_as_xtream_series_api_and_grouped(self):
        ch1 = Channel()
        ch1.id, ch1.name, ch1.logo, ch1.archive_days = '4099', 'Jednotka HD', 'https://image.test/1.png', 7
        ch2 = Channel()
        ch2.id, ch2.name, ch2.logo, ch2.archive_days = '4146', 'Dvojka HD', 'https://image.test/2.png', 7
        self.magio.channels.return_value = [ch1, ch2]
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        self.magio._epg_days = {today: (time.monotonic(), [
            self._make_series_airing('4099', 50001, 'Teoria III.', -600, 25, episode_id=1, episode_title='Pilot'),
            self._make_series_airing('4099', 50002, 'Teoria III.', -500, 25, episode_id=2, episode_title='Druha'),
            self._make_series_airing('4146', 50003, 'Teoria III.', -180, 25, episode_id=1, episode_title='Pilot'),
            self._make_series_airing('4146', 50004, 'Teoria IV.', -120, 25, episode_id=5, season_number=4),
            self._make_series_airing('4099', 50005, 'Bluey', -90, 7, episode_id=12, season_number=None, mscname='MSEPGC_Kids'),
            self._make_series_airing('4099', 50006, 'Spot KENO', -80, 3, episode_id=52),
            self._make_airing('4099', 50007, 'Just Film', -200, 90, year='2022'),
            self._make_series_airing('4099', 50008, 'Bluey', -5, 25, episode_id=13),
        ])}

        with patch('xtream._offpeak_score', return_value=0):
            cats = self.api('get_series_categories')
            self.assertEqual(cats.status_code, 200)
            self.assertEqual(
                cats.json,
                [
                    {'category_id': '4099', 'category_name': 'Jednotka HD', 'parent_id': 0},
                    {'category_id': '4146', 'category_name': 'Dvojka HD', 'parent_id': 0},
                ],
            )
            all_series = self.api('get_series').json
            self.assertEqual([s['name'] for s in all_series], ['Bluey', 'Teoria'])
            self.assertEqual([s['name'] for s in self.api('get_series', category_id='4146').json], ['Teoria'])

            teoria = next(s for s in all_series if s['name'] == 'Teoria')
            self.assertTrue(0 < teoria['series_id'] <= 0x7FFFFFFF)
            self.assertIsNone(teoria['rating'])
            self.assertIsInstance(teoria['last_modified'], int)
            self.assertIsInstance(teoria['episode_run_time'], int)

            info = self.api('get_series_info', series_id=teoria['series_id']).json
            self.assertEqual([s['season_number'] for s in info['seasons']], [3, 4])
            self.assertEqual([s['episode_count'] for s in info['seasons']], [2, 1])
            self.assertIsNone(info['seasons'][0]['air_date'])
            s3_eps = info['episodes']['3']
            self.assertEqual([e['episode_num'] for e in s3_eps], [1, 2])
            self.assertEqual(s3_eps[0]['title'], 'Pilot')
            self.assertEqual(s3_eps[0]['container_extension'], 'm3u8')
            self.assertIsNone(s3_eps[0]['info']['rating'])
            self.assertEqual(info['episodes']['4'][0]['title'], 'Teoria S04E05')

            ep1_id = int(s3_eps[0]['id'])
            ep_entry = self.service.vod_series_episode(ep1_id)
            self.assertEqual(ep_entry['schedule_id'], '50003')

            bluey = next(s for s in all_series if s['name'] == 'Bluey')
            b_info = self.api('get_series_info', series_id=bluey['series_id']).json
            self.assertEqual(list(b_info['episodes'].keys()), ['1'])
            self.assertEqual([e['episode_num'] for e in b_info['episodes']['1']], [12])

        self.assertEqual(self.api('get_series_info', series_id=999999).json, {})
        with patch.dict(os.environ, MAGIO_XTREAM_ARCHIVE_SERIES='0'):
            self.assertEqual(self.api('get_series_categories').json, [])
            self.assertEqual(self.api('get_series').json, [])

    def test_archive_series_includes_all_categories_with_episode_number(self):
        ch = Channel()
        ch.id, ch.name, ch.logo, ch.archive_days = '4099', '24 HD', 'https://image.test/1.png', 7
        self.magio.channels.return_value = [ch]
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        self.magio._epg_days = {today: (time.monotonic(), [
            self._make_series_airing('4099', 70001, 'Cestomania III', -600, 30, episode_id=1, mscname='EPG_CATEGORIES_V2_ID.81'),
            self._make_series_airing('4099', 70002, 'Cestomania IV', -540, 30, episode_id=2, mscname='EPG_CATEGORIES_V2_ID.81'),
            self._make_series_airing('4099', 70003, 'Duel', -480, 25, episode_id=10, mscname='EPG_CATEGORIES_V2_ID.31'),
            self._make_series_airing('4099', 70004, 'Aktualne 24', -420, 25, episode_id=1, mscname='EPG_CATEGORIES_V2_ID.20'),
            self._make_series_airing('4099', 70005, 'Svetovy pohar', -360, 90, episode_id=2, mscname='EPG_CATEGORIES_V2_ID.40'),
            self._make_series_airing('4099', 70006, 'Bohosluzba', -300, 90, episode_id=4, mscname='EPG_CATEGORIES_V2_ID.73'),
            # Excluded: too short (< 5 min) or missing episodeId
            self._make_series_airing('4099', 70101, 'KENO 10', -120, 3, episode_id=52, mscname='EPG_CATEGORIES_V2_ID.31'),
            self._make_airing('4099', 70102, 'Film bez epizody', -200, 90, year='2022'),
        ])}

        with patch('xtream._offpeak_score', return_value=0):
            all_series = self.api('get_series').json
            names = {s['name'] for s in all_series}
            self.assertEqual(names, {
                'Cestomania',
                'Duel',
                'Aktualne 24',
                'Svetovy pohar',
                'Bohosluzba',
            })
            cesto = next(s for s in all_series if s['name'] == 'Cestomania')
            info = self.api('get_series_info', series_id=cesto['series_id']).json
            self.assertEqual([s['season_number'] for s in info['seasons']], [3, 4])
            self.assertEqual([s['episode_count'] for s in info['seasons']], [1, 1])

    def test_archive_movies_includes_kids_movies_documentaries_and_movie_franchises(self):
        ch = Channel()
        ch.id, ch.name, ch.logo, ch.archive_days = '4099', 'Jednotka HD', 'https://image.test/1.png', 7
        self.magio.channels.return_value = [ch]
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)

        def make_movie_airing(schedule_id, title, start_offset_min, duration_min, mscname, year, series_id=None, episode_id=None):
            a = self._make_airing('4099', schedule_id, title, start_offset_min, duration_min, mscname=mscname, year=year, episode_id=episode_id)
            a['program']['programValue']['seriesId'] = series_id
            return a

        self.magio._epg_days = {today: (time.monotonic(), [
            # Kids & animated movies without episodeId -> included
            make_movie_airing(80001, 'Doba ladova 2', -900, 90, 'EPG_CATEGORIES_V2_ID.55', '2006'),
            make_movie_airing(80002, 'Byl jednou jeden kral', -800, 105, 'EPG_CATEGORIES_V2_ID.50', '1954'),
            # Movie franchise sharing seriesId with distinct titles AND distinct years -> included
            make_movie_airing(80003, 'Rambo I.', -700, 100, 'EPG_CATEGORIES_V2_ID.1T', '1982', series_id='rambo'),
            make_movie_airing(80004, 'Rambo II.', -600, 100, 'EPG_CATEGORIES_V2_ID.1T', '1985', series_id='rambo'),
            make_movie_airing(80005, 'Rambo III.', -500, 90, 'EPG_CATEGORIES_V2_ID.1T', '1988', series_id='rambo'),
            # Feature documentary & musical (>= 60 min, has year, no episodeId) -> included
            make_movie_airing(80006, 'Karel', -400, 145, 'EPG_CATEGORIES_V2_ID.23', '2020'),
            make_movie_airing(80007, 'Na skle malovane', -300, 105, 'EPG_CATEGORIES_V2_ID.65', '1980'),
            # Excluded: short doc (< 60 min), doc without year, TV series with episodeId
            make_movie_airing(80008, 'Kratky dokument', -200, 30, 'EPG_CATEGORIES_V2_ID.23', '2024'),
            make_movie_airing(80009, 'Dokument bez roku', -180, 70, 'EPG_CATEGORIES_V2_ID.23', None),
            make_movie_airing(80010, 'Bluey', -150, 10, 'EPG_CATEGORIES_V2_ID.55', '2022', series_id='bluey', episode_id='5'),
            # Series sharing seriesId with distinct titles and SAME year -> still excluded
            make_movie_airing(80011, 'Show cast 1', -120, 45, 'EPG_CATEGORIES_V2_ID.10', '2024', series_id='sameshow'),
            make_movie_airing(80012, 'Show cast 2', -90, 45, 'EPG_CATEGORIES_V2_ID.10', '2024', series_id='sameshow'),
        ])}

        with patch('xtream._offpeak_score', return_value=0):
            titles = {m['title'] for m in self.service.vod_movies()}
        self.assertEqual(titles, {
            'Doba ladova 2',
            'Byl jednou jeden kral',
            'Rambo I.',
            'Rambo II.',
            'Rambo III.',
            'Karel',
            'Na skle malovane',
        })

    def test_stray_episode_id_without_series_id_or_season_reclassified_safely(self):
        ch = Channel()
        ch.id, ch.name, ch.logo, ch.archive_days = '4044', 'Markiza HD', 'https://image.test/1.png', 7
        self.magio.channels.return_value = [ch]
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        self.magio._epg_days = {today: (time.monotonic(), [
            # Movie with stray episodeId (no seriesId, no seasonNumber, has year, fiction cat)
            self._make_series_airing(
                '4044', 90001, 'Zelanie pre Jeziska', -300, 150,
                episode_id=24, season_number=None, series_id=None,
                mscname='EPG_CATEGORIES_V2_ID.14', year='2021',
            ),
            # Short spot / anthem with stray episodeId, no seriesId, no seasonNumber, no year
            self._make_series_airing(
                '4044', 90002, 'Hymna SR', -150, 10,
                episode_id=14, season_number=None, series_id=None,
                mscname='EPG_CATEGORIES_V2_ID.20', year=None,
            ),
            # Shows of channels that never send seriesId -> not movies
            self._make_series_airing(
                '4044', 90004, 'Panorama - Panorama', -110, 30,
                episode_id=1487, series_id=None, mscname='EPG_CATEGORIES_V2_ID.10', year='2026',
            ),
            self._make_series_airing(
                '4044', 90005, 'Dom - odc. 16/25', -80, 70,
                episode_id=16, series_id=None, mscname='EPG_CATEGORIES_V2_ID.12', year='1996',
            ),
            # Real series missing seriesId but WITH seasonNumber -> stays in series
            self._make_series_airing(
                '4044', 90003, 'Einsteinove zahady I', -120, 60,
                episode_id=1, season_number='1', series_id=None,
                mscname='EPG_CATEGORIES_V2_ID.11', year='2024',
            ),
        ])}

        with patch('xtream._offpeak_score', return_value=0):
            movie_titles = {m['title'] for m in self.service.vod_movies()}
            series_names = {s['name'] for s in self.api('get_series').json}

        self.assertEqual(movie_titles, {'Zelanie pre Jeziska'})
        self.assertNotIn('Zelanie pre Jeziska', series_names)
        self.assertNotIn('Hymna SR', movie_titles)
        self.assertNotIn('Hymna SR', series_names)
        self.assertIn('Einsteinove zahady', series_names)

    def test_episodes_sharing_a_number_without_season_are_all_kept(self):
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        airings = [
            self._make_series_airing('4099', 91001, 'Gumball', -300, 15, episode_id=14, episode_title='Hmat'),
            self._make_series_airing('4099', 91002, 'Gumball', -240, 15, episode_id=14, episode_title='Rutina'),
            self._make_series_airing('4099', 91003, 'Gumball', -180, 15, episode_id=14, episode_title='Hmat'),
            # With a season the number is reliable, so a differently spelled title is still a repeat.
            self._make_series_airing('4099', 91004, 'Teoria', -120, 15, episode_id=3, season_number=2, episode_title='Pilot'),
            self._make_series_airing('4099', 91005, 'Teoria', -60, 15, episode_id=3, season_number=2, episode_title='Pilotny diel'),
        ]

        def episodes(rows, name):
            self.magio._epg_days = {today: (time.monotonic(), rows)}
            self.service._series_cache['at'] = 0.0
            series = next(s for s in self.api('get_series').json if s['name'] == name)
            found = self.api('get_series_info', series_id=series['series_id']).json['episodes']
            return {e['title']: (e['id'], e['episode_num']) for eps in found.values() for e in eps}

        with patch('xtream._offpeak_score', return_value=0):
            both = episodes(airings, 'Gumball')
            self.assertEqual({t: n for t, (_, n) in both.items()}, {'Hmat': 14, 'Rutina': 14})
            self.assertEqual(self.service.vod_series_episode(both['Hmat'][0])['schedule_id'], '91003')
            self.assertEqual(self.service.vod_series_episode(both['Rutina'][0])['schedule_id'], '91002')
            self.assertEqual(list(episodes(airings, 'Teoria')), ['Pilotny diel'])
            # The ID stays the same when the other episode leaves the archive.
            self.assertEqual(episodes(airings[1:2], 'Gumball')['Rutina'], both['Rutina'])

    def test_series_episode_routes_proxy_stitched_hls_and_dash_and_reject_invalid(self):
        today = self.now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        self.magio._epg_days = {today: (time.monotonic(), [
            self._make_series_airing('4099', 60000, 'Prev Show', -210, 30, episode_id=1),
            self._make_series_airing('4099', 60001, 'Main Show', -180, 30, episode_id=2, season_number=2, episode_title='Ep Two'),
            self._make_series_airing('4099', 60002, 'Next Show', -150, 30, episode_id=3),
        ])}
        self.magio.programme_stream_info = Mock(side_effect=lambda sid: f'info:{sid}')
        series = next(s for s in self.api('get_series').json if s['name'] == 'Main Show')
        ep_id = int(self.api('get_series_info', series_id=series['series_id']).json['episodes']['2'][0]['id'])

        with patch('xtream.proxy_hls_stitched_master', return_value=Response('#EXTM3U\n', mimetype='application/vnd.apple.mpegurl')) as stitch_mock:
            resp = self.client.get(f'/series/iptv/local-secret/{ep_id}.m3u8')
            self.assertEqual(resp.status_code, 200)
            stitch_mock.assert_called_once()
            parts_spec, pub_url, session_key = stitch_mock.call_args.args
            self.assertEqual(session_key, 'archive-vod:4099:60001')
            self.assertEqual([role for role, _, _, _ in parts_spec], ['prev', 'main', 'next'])

        opt = self.client.options(f'/series/iptv/local-secret/{ep_id}.m3u8')
        self.assertEqual(opt.status_code, 204)
        self.assertIn('Access-Control-Allow-Origin', opt.headers)

        with patch('xtream.proxy_manifest', return_value=Response('<MPD/>', mimetype='application/dash+xml')) as mpd_mock:
            resp = self.client.get(f'/series/iptv/local-secret/{ep_id}.mpd')
            self.assertEqual(resp.status_code, 200)
            mpd_mock.assert_called_once()

        self.assertEqual(self.client.get('/series/iptv/local-secret/123456.m3u8').status_code, 404)
        self.assertEqual(self.client.get(f'/series/iptv/local-secret/{ep_id}.mkv').status_code, 415)
        self.assertEqual(self.client.get(f'/series/iptv/wrong/{ep_id}.m3u8').status_code, 401)

class ArchiveApiTests(unittest.TestCase):
    def test_content_classification_uses_provider_category_and_preserves_episode_identity(self):
        for category, title, series_id, expected, season in [
            ('MSEPGC_MV', 'Film', None, 'movie', None),
            ('MSEPGC_Series', 'Kosti III.', 'series-1', 'episode', 3),
            ('MSEPGC_Kids', 'Rozprávka II', 'series-2', 'episode', 2),
            ('MSEPGC_News', 'Správy', 'news-1', 'other', None),
            ('MSEPGC_Sports', 'Futbal', None, 'other', None),
            ('EPG_CATEGORIES_V2_ID.14', 'Film', 'movie-1', 'movie', None),
            ('EPG_CATEGORIES_V2_ID.1G', 'Poirot VIII.', 'series-3', 'episode', 8),
            ('EPG_CATEGORIES_V2_ID.1J', 'Alžbetin dvor', 'series-4', 'episode', None),
            ('EPG_CATEGORIES_V2_ID.52', 'Rozprávka II', 'series-5', 'episode', 2),
            ('EPG_CATEGORIES_V2_ID.2G', 'Peniaze', 'news-2', 'other', None),
            (None, 'Nezaradené', None, 'other', None),
        ]:
            with self.subTest(category=category):
                data = {'programId': 77, 'title': title, 'episodeTitle': 'Epizóda', 'description': 'Popis',
                        'programValue': {'episodeId': None if expected == 'movie' else '5', 'seasonNumber': None, 'creationYear': '2019', 'seriesId': series_id},
                        'images': [], 'programRole': {'directors': [], 'actors': []},
                        'programCategory': {'mscname': category, 'subCategories': []}}
                programme = MagioGo._programme_data(data)
                self.assertEqual(programme.description, 'Popis')
                self.assertEqual(programme.metadata['media_type'], expected)
                self.assertEqual(programme.seasonNo, season)
                self.assertEqual(programme.episodeNo, None if expected == 'movie' else 5)
                if expected == 'episode':
                    self.assertEqual(programme.metadata['series_name'], title.split(' ')[0] if season else title)

    def test_guide_window_serves_all_channels_from_one_paced_day_fetch(self):
        with tempfile.TemporaryDirectory() as directory:
            magio = MagioGo(directory, 'test', 'test')
            data = {'programId': 77, 'title': 'Správy', 'episodeTitle': '', 'description': '',
                    'programValue': {'episodeId': None, 'seasonNumber': None, 'creationYear': None},
                    'images': [], 'programRole': {'directors': [], 'actors': []}, 'programCategory': None}
            now = dt.datetime.now(dt.UTC)
            def airing(channel, hours, schedule):
                return {'channel': {'id': channel}, 'scheduleId': schedule, 'program': data,
                        'startTimeUTC': int((now + dt.timedelta(hours=hours)).timestamp() * 1000),
                        'endTimeUTC': int((now + dt.timedelta(hours=hours + 1)).timestamp() * 1000), 'duration': 3600}
            shared = airing(4099, -1, 1)
            release = threading.Event()
            def day(day):
                release.wait(5)
                return [shared, airing(4146, -1, 2), airing(4099, -30 * 24, 3)]
            window = (now - dt.timedelta(days=1), now + dt.timedelta(days=1))
            with patch.object(magio, '_login'), patch.object(magio, '_epg_day', side_effect=day) as fetch:
                with self.assertRaises(ApiCooldownError):
                    magio.guide_window('4099', *window)
                release.set()
                for _ in range(100):
                    if magio._guide_filler is None:
                        break
                    time.sleep(0.01)
                first = magio.guide_window('4099', *window)
                second = magio.guide_window('4146', *window)
            self.assertEqual(fetch.call_count, 3)
            today = now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
            self.assertEqual(fetch.call_args_list[0].args[0], today)
            self.assertEqual([p.metadata['schedule_id'] for p in first], ['1'])
            self.assertEqual([p.metadata['schedule_id'] for p in second], ['2'])

    def test_guide_days_survive_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            today = dt.datetime.now(dt.UTC).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
            magio = MagioGo(directory, 'test', 'test')
            magio._store_guide_day(today, [{'scheduleId': 1}])
            magio._store_guide_day(today - dt.timedelta(days=30), [{'scheduleId': 2}])
            restarted = MagioGo(directory, 'test', 'test')
            self.assertEqual(list(restarted._epg_days), [today])
            self.assertEqual(restarted._epg_days[today][1], [{'scheduleId': 1}])
            self.assertFalse(restarted._guide_day_stale(today, dt.datetime.now(dt.UTC).replace(tzinfo=None)))

    def test_channel_epg_paginates_filters_channels_and_preserves_schedule_id(self):
        with tempfile.TemporaryDirectory() as directory:
            magio = MagioGo(directory, 'test', 'test')
            data = {'programId': 77, 'title': 'Správy', 'episodeTitle': '', 'description': '',
                    'programValue': {'episodeId': None, 'seasonNumber': None, 'creationYear': None},
                    'images': [], 'programRole': {'directors': [], 'actors': []}, 'programCategory': None}
            now = dt.datetime.now(dt.UTC)
            airing = {'channel': {'id': 4099}, 'scheduleId': 12345678901, 'program': data,
                      'startTimeUTC': int((now - dt.timedelta(hours=2)).timestamp() * 1000),
                      'endTimeUTC': int((now - dt.timedelta(hours=1)).timestamp() * 1000), 'duration': 3600}
            pages = [{'items': [{'programs': [dict(airing, channel={'id': 999})]}], 'totalCount': 2},
                     {'items': [{'programs': [airing]}], 'totalCount': 2}]
            with patch.object(magio, '_login'), patch.object(magio, '_get', side_effect=pages) as get:
                result = magio.channel_epg('4099', now - dt.timedelta(days=7), now)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].id, 77)
            self.assertEqual(result[0].metadata['schedule_id'], '12345678901')
            self.assertTrue(result[0].is_replyable)
            self.assertEqual([call.kwargs['params']['offset'] for call in get.call_args_list], [0, 1])
            self.assertTrue(all(call.kwargs['max_wait'] == 5 for call in get.call_args_list))
            self.assertIn('channel.id=in=(4099);endTime=ge=', get.call_args.kwargs['params']['filter'])
            self.assertNotIn('list', get.call_args.kwargs['params'])
            with patch.object(magio, '_login') as login, self.assertRaises(ValueError):
                magio.channel_epg('4099 or true', now, now)
            login.assert_not_called()
