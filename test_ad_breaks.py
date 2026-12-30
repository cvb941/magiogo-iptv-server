import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from flask import Flask

import dash_proxy
from ad_breaks import (
    AdBreaksService,
    ad_break_offsets,
    calibrate_blocks,
    init_ad_breaks,
    map_blocks_to_player,
    parse_ad_blocks,
    parse_media_house,
)


SCHED_ID = '138982780219507'


def make_payload():
    return {
        'success': True,
        'adSkipPolicy': 'PARTIAL_SKIPPABLE',
        'adBlocks': [
            {
                'id': 2,
                'adStartTimeUTC': '2026-12-28T16:26:16.000Z',
                'adSkipTimeUTC': '2026-12-28T16:29:16.000Z',
                'adEndTimeUTC': '2026-12-28T16:35:30.000Z',
            },
            {
                'id': 1,
                'adStartTimeUTC': '2026-12-28T16:05:25.000Z',
                'adSkipTimeUTC': '2026-12-28T16:06:59.000Z',
                'adEndTimeUTC': '2026-12-28T16:06:59.000Z',
            },
        ],
    }


class AdBreakParsingTests(unittest.TestCase):
    def test_parse_blocks_sorts_and_skips_invalid(self):
        payload = make_payload()
        payload['adBlocks'].append({'adStartTimeUTC': 'bad', 'adEndTimeUTC': None})
        payload['adBlocks'].append({'adStartTimeUTC': '2026-12-28T16:40:00.000Z', 'adEndTimeUTC': '2026-12-28T16:40:00.200Z'})
        # Too-short (< 30 s) and too-long (> 240 s) blocks without adSkipTimeUTC are dropped.
        payload['adBlocks'].append({'adStartTimeUTC': '2026-12-28T16:45:00.000Z', 'adSkipTimeUTC': None,
                                    'adEndTimeUTC': '2026-12-28T16:45:14.000Z'})
        payload['adBlocks'].append({'adStartTimeUTC': '2026-12-28T17:20:00.000Z', 'adSkipTimeUTC': None,
                                    'adEndTimeUTC': '2026-12-28T17:35:12.000Z'})
        # Magio published this one for a film that ran without a break.
        payload['adBlocks'].append({'adStartTimeUTC': '2026-12-28T17:07:18.000Z', 'adSkipTimeUTC': None,
                                    'adEndTimeUTC': '2026-12-28T17:15:22.000Z'})
        # Plausible blocks without adSkipTimeUTC (30 s - 240 s) are preserved with uncertain=True.
        payload['adBlocks'].append({'adStartTimeUTC': '2026-12-28T17:40:00.000Z', 'adSkipTimeUTC': None,
                                    'adEndTimeUTC': '2026-12-28T17:43:12.000Z'})
        blocks, policy = parse_ad_blocks(payload)
        self.assertEqual(policy, 'PARTIAL_SKIPPABLE')
        self.assertEqual(len(blocks), 3)
        self.assertNotIn('uncertain', blocks[0])
        self.assertAlmostEqual(blocks[0]['start'], 1798473925.0, places=2)
        self.assertAlmostEqual(blocks[0]['end'], 1798474019.0, places=2)
        self.assertNotIn('uncertain', blocks[1])
        self.assertAlmostEqual(blocks[1]['start'], 1798475176.0, places=2)
        self.assertAlmostEqual(blocks[1]['skip'], 1798475356.0, places=2)
        self.assertTrue(blocks[2]['uncertain'])
        self.assertEqual(blocks[2]['skip'], blocks[2]['end'])
        self.assertAlmostEqual(blocks[2]['end'] - blocks[2]['start'], 192.0, places=2)

    def test_map_non_stitched_uses_t0(self):
        t0 = 1798473900.313
        blocks = [{'start': 1798473925.0, 'end': 1798474019.0, 'skip': 1798474019.0}]
        mapped = map_blocks_to_player(blocks, t0=t0)
        self.assertEqual(len(mapped), 1)
        self.assertAlmostEqual(mapped[0]['start'], 24.687, places=2)
        self.assertAlmostEqual(mapped[0]['end'], 118.687, places=2)
        self.assertEqual(map_blocks_to_player(blocks, t0=0.0), [])

    def test_map_stitched_places_main_after_preroll_offset(self):
        # 300 s prev tail slice from epoch 1798473600, then main starting at 1798473900.313.
        layout = [(0.0, 1798473600.0, 300.0), (300.0, 1798473900.313, 3600.0)]
        blocks = [
            {'start': 1798473925.0, 'end': 1798474019.0, 'skip': 1798474019.0},
            {'start': 1798473000.0, 'end': 1798473050.0, 'skip': 1798473050.0},
        ]
        mapped = map_blocks_to_player(blocks, parts=layout)
        self.assertEqual(len(mapped), 1)
        self.assertAlmostEqual(mapped[0]['start'], 300.0 + (1798473925.0 - 1798473900.313), places=2)
        self.assertAlmostEqual(mapped[0]['end'], 300.0 + (1798474019.0 - 1798473900.313), places=2)

    def test_stitched_keeps_the_time_a_break_becomes_skippable(self):
        blocks = [{'start': 1798474000.0, 'end': 1798474300.0, 'skip': 1798474180.0}]
        single, = map_blocks_to_player(blocks, t0=1798473900.0)
        stitched, = map_blocks_to_player(blocks, parts=[(0.0, 1798473900.0, 1000.0)])
        self.assertEqual(single, {'start': 100.0, 'end': 400.0, 'skipAfter': 280.0})
        self.assertEqual(stitched, single)

    def test_uncertain_flag_propagates_and_is_not_merged_with_confirmed(self):
        t0 = 1798473900.0
        blocks = [
            {'start': 1798474000.0, 'end': 1798474192.0, 'skip': 1798474192.0, 'uncertain': True},
            {'start': 1798474500.0, 'end': 1798474620.0, 'skip': 1798474620.0, 'uncertain': True},
            {'start': 1798474620.0, 'end': 1798474700.0, 'skip': 1798474700.0},
        ]
        calibrated = calibrate_blocks(blocks, 'CME')
        self.assertTrue(calibrated[0]['uncertain'])
        self.assertNotIn('uncertain', calibrated[2])

        mapped_single = map_blocks_to_player(calibrated, t0=t0)
        self.assertEqual([(m['start'], m['end'], m.get('uncertain', False)) for m in mapped_single],
                         [(108.0, 300.0, True), (608.0, 728.0, True), (728.0, 808.0, False)])

        layout = [(0.0, t0, 1000.0)]
        mapped_stitched = map_blocks_to_player(calibrated, parts=layout)
        self.assertEqual([(m['start'], m['end'], m.get('uncertain', False)) for m in mapped_stitched],
                         [(108.0, 300.0, True), (608.0, 728.0, True), (728.0, 808.0, False)])


class AdBreakCalibrationTests(unittest.TestCase):
    BLOCK = [{'start': 1000.0, 'end': 1554.0, 'skip': 1180.0}]

    def test_unknown_broadcaster_is_left_as_published(self):
        self.assertEqual(calibrate_blocks(self.BLOCK, None), self.BLOCK)
        self.assertEqual(calibrate_blocks(self.BLOCK, 'SOMEONE'), self.BLOCK)

    def test_cme_shifts_the_whole_break_without_changing_its_length(self):
        block, = calibrate_blocks(self.BLOCK, 'CME')
        self.assertAlmostEqual(block['start'], 1008.0)
        self.assertAlmostEqual(block['end'], 1562.0)
        self.assertAlmostEqual(block['skip'], 1188.0)

    def test_joj_ends_later_but_before_the_shortest_trailing_promo(self):
        block, = calibrate_blocks(self.BLOCK, 'JOJ')
        self.assertAlmostEqual(block['start'], 1000.0)
        self.assertAlmostEqual(block['end'], 1599.0)
        self.assertAlmostEqual(block['skip'], 1180.0)

    def test_media_house_is_read_from_the_payload(self):
        self.assertEqual(parse_media_house({'mediaHouse': ' joj '}), 'JOJ')
        self.assertIsNone(parse_media_house({'mediaHouse': ''}))
        self.assertIsNone(parse_media_house({}))
        self.assertIsNone(parse_media_house(None))

    def test_environment_overrides_defaults_and_ignores_garbage(self):
        with patch.dict(os.environ, {'MAGIO_AD_BREAK_OFFSETS': '{"joj": [-5, 60], "tv9": [1, 2], "bad": ["x", 1], "huge": [0, 99999]}'}):
            offsets = ad_break_offsets()
            self.assertEqual(offsets['JOJ'], (-5.0, 60.0))
            self.assertEqual(offsets['TV9'], (1.0, 2.0))
            self.assertEqual(offsets['CME'], (8.0, 8.0))
            self.assertNotIn('BAD', offsets)
            self.assertNotIn('HUGE', offsets)
            block, = calibrate_blocks(self.BLOCK, 'JOJ')
            self.assertAlmostEqual(block['start'], 995.0)
            self.assertAlmostEqual(block['end'], 1614.0)
        for broken in ('not json', '[1, 2]'):
            with patch.dict(os.environ, {'MAGIO_AD_BREAK_OFFSETS': broken}):
                self.assertEqual(ad_break_offsets()['CME'], (8.0, 8.0))

    def test_blocks_collapsed_by_a_shift_are_dropped(self):
        with patch.dict(os.environ, {'MAGIO_AD_BREAK_OFFSETS': '{"X": [100, -100]}'}):
            self.assertEqual(calibrate_blocks([{'start': 0.0, 'end': 50.0, 'skip': 10.0}], 'X'), [])


class AdBreaksServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.http = Mock()
        self.xtream = Mock()
        self.xtream._cached_epg.return_value = {
            'at': time.time(),
            'programmes': [
                {'schedule_id': SCHED_ID, 'start': 1798473900, 'end': 1798481700, 'title': 'Show'},
            ],
        }
        self.service = AdBreaksService(storage_dir=self.tmp.name, xtream=self.xtream, session=self.http)

    def _response(self, status=200, payload=None):
        resp = Mock()
        resp.status_code = status
        resp.json.return_value = payload if payload is not None else {}
        return resp

    def test_caches_in_memory_and_on_disk(self):
        self.http.get.return_value = self._response(200, make_payload())
        first = self.service.get_schedule(SCHED_ID, channel_id='4044')
        second = self.service.get_schedule(SCHED_ID, channel_id='4044')
        self.assertFalse(first['stale'])
        self.assertEqual(len(first['blocks']), 2)
        self.assertEqual(first, second)
        self.assertEqual(self.http.get.call_count, 1)

        # Fresh instance must hit the disk cache without another HTTP request.
        second_http = Mock()
        other = AdBreaksService(storage_dir=self.tmp.name, xtream=self.xtream, session=second_http)
        cached = other.get_schedule(SCHED_ID, channel_id='4044')
        self.assertEqual(len(cached['blocks']), 2)
        second_http.get.assert_not_called()

    def test_417_and_400_return_empty_cached_blocks(self):
        self.http.get.return_value = self._response(417, {'errorMessage': 'ads not required'})
        result = self.service.get_schedule('999999', channel_id='1')
        self.assertEqual(result['policy'], 'NO_ADS')
        self.assertEqual(result['blocks'], [])
        self.service.get_schedule('999999', channel_id='1')
        self.assertEqual(self.http.get.call_count, 1)

        self.http.get.return_value = self._response(400, {'errorMessage': 'schedule not found in epg'})
        missing = self.service.get_schedule('888888', channel_id='1')
        self.assertEqual(missing['policy'], 'NOT_FOUND')
        self.assertEqual(missing['blocks'], [])

    def test_transient_failure_serves_stale_cache(self):
        self.http.get.return_value = self._response(200, make_payload())
        fresh = self.service.get_schedule(SCHED_ID, channel_id='4044')
        # Expire the in-memory and disk entry by backdating both.
        with self.service.lock:
            self.service.mem[SCHED_ID]['at'] -= 7200
        self.service.get_schedule(SCHED_ID, channel_id='4044')
        self.assertEqual(self.http.get.call_count, 1)

        path = self.service._disk_path(SCHED_ID)
        disk = json.loads(path.read_text(encoding='utf-8'))
        disk['at'] -= 7200
        disk['ttl'] = 1
        path.write_text(json.dumps(disk), encoding='utf-8')
        self.service.mem[SCHED_ID]['at'] = time.time() - 3600
        self.service.mem[SCHED_ID]['ttl'] = 1

        self.http.get.side_effect = requests.ConnectionError('boom')
        stale = self.service.get_schedule(SCHED_ID, channel_id='4044')
        self.assertTrue(stale['stale'])
        self.assertEqual(stale['blocks'], fresh['blocks'])

    def _populate_session(self, sid, key_name, hls_extra=None, hls_cache=None):
        now = time.monotonic()
        hls = {'t0': 1798473900.313, 'live': False, 'started_dynamic': False, 'public_url': 'http://proxy.test'}
        if hls_extra:
            hls.update(hls_extra)
        dash_proxy.SEGMENT_SESSIONS[sid] = {
            'origins': [], 'cookies': {}, 'user_agent': 'UA', 'expires': now + 3600,
            'manifest_url': 'http://cdn.test/m.mpd', 'manifest': b'', 'manifest_time': now,
            'live_windows': {}, 'live': hls['live'], 'hls': hls,
        }
        dash_proxy.HLS_CACHE[sid] = hls_cache or {'tracks': {'video': [], 'audio': []}, 'is_dynamic': False}
        dash_proxy.CHANNEL_SESSIONS[(key_name, 'http://proxy.test')] = sid

    def tearDown(self):
        with dash_proxy.SEGMENT_SESSIONS_LOCK:
            for key, sid in list(dash_proxy.CHANNEL_SESSIONS.items()):
                if str(key[0]).startswith('hls:test-') or str(key[0]).startswith('hls:archive:4044') or str(key[0]).startswith('hls:4044'):
                    dash_proxy.CHANNEL_SESSIONS.pop(key, None)
                    dash_proxy.SEGMENT_SESSIONS.pop(sid, None)
                    dash_proxy.HLS_CACHE.pop(sid, None)

    def _make_app(self):
        app = Flask(__name__)
        service = init_ad_breaks(app, self.xtream, storage_dir=self.tmp.name)
        service.session = self.http
        return app

    def test_endpoint_archive_session_maps_to_t0(self):
        self.http.get.return_value = self._response(200, make_payload())
        sid = 'a' * 32
        self._populate_session(sid, f'hls:archive:4044:{SCHED_ID}')
        client = self._make_app().test_client()
        resp = client.get(f'/hls/{sid}/adbreaks')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get('Access-Control-Allow-Origin'), '*')
        data = resp.get_json()
        self.assertTrue(data['enabled'])
        self.assertEqual(data['kind'], 'archive')
        self.assertEqual(data['scheduleId'], SCHED_ID)
        self.assertEqual(len(data['adBreaks']), 2)
        self.assertAlmostEqual(data['adBreaks'][0]['start'], 1798473925.0 - 1798473900.313, places=2)
        self.assertAlmostEqual(data['adBreaks'][0]['end'], 1798474019.0 - 1798473900.313, places=2)

        opt = client.options(f'/hls/{sid}/adbreaks')
        self.assertEqual(opt.status_code, 204)
        self.assertEqual(opt.headers.get('Access-Control-Allow-Origin'), '*')

    def test_endpoint_applies_broadcaster_calibration_to_cached_raw_blocks(self):
        payload = make_payload()
        payload['mediaHouse'] = 'CME'
        self.http.get.return_value = self._response(200, payload)
        sid = 'd' * 32
        self._populate_session(sid, f'hls:archive:4044:{SCHED_ID}')
        client = self._make_app().test_client()
        data = client.get(f'/hls/{sid}/adbreaks').get_json()
        self.assertEqual(data['mediaHouse'], 'CME')
        self.assertAlmostEqual(data['adBreaks'][0]['start'], 1798473925.0 - 1798473900.313 + 8.0, places=2)
        self.assertAlmostEqual(data['adBreaks'][0]['end'], 1798474019.0 - 1798473900.313 + 8.0, places=2)
        with patch.dict(os.environ, {'MAGIO_AD_BREAK_OFFSETS': '{"CME": [0, 0]}'}):
            retuned = client.get(f'/hls/{sid}/adbreaks').get_json()
        self.assertAlmostEqual(retuned['adBreaks'][0]['start'], 1798473925.0 - 1798473900.313, places=2)
        self.assertEqual(self.http.get.call_count, 1)

    def test_endpoint_live_session_uses_current_epg_programme(self):
        self.http.get.return_value = self._response(200, make_payload())
        sid = 'b' * 32
        now = time.time()
        self.xtream._cached_epg.return_value = {
            'at': now,
            'programmes': [{'schedule_id': SCHED_ID, 'start': now - 600, 'end': now + 1800}],
        }
        self._populate_session(sid, 'hls:4044', hls_extra={'t0': 1798473900.313, 'live': True, 'started_dynamic': True})
        client = self._make_app().test_client()
        resp = client.get(f'/hls/{sid}/adbreaks')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data['kind'], 'live')
        self.assertEqual(data['scheduleId'], SCHED_ID)
        self.assertEqual(len(data['adBreaks']), 2)
        self.assertAlmostEqual(data['adBreaks'][0]['start'], 1798473925.0 - 1798473900.313, delta=0.01)

    def test_endpoint_stitched_archive_vod(self):
        self.http.get.return_value = self._response(200, make_payload())
        sid = 'c' * 32
        video_track = {
            'timescale': 90000,
            'segments': [(4.0, '0/1.m4s', 1798473600000), (4.0, '0/2.m4s', 1798473604000)],
        }
        # Build a clean 300 s prev slice: 75 segments of 4 s.
        prev_segs = [(4.0, f'0/{i}.m4s', (1798473300 + i * 4) * 90000) for i in range(75)]
        main_segs = [(4.0, f'0/{i}.m4s', int(1798473900.313 * 90000) + i * 360000) for i in range(900)]
        _ = video_track
        hls_cache = {
            'stitched': True,
            'start_offset': 300.0,
            'is_dynamic': False,
            'tracks': {'video': [{'segments': prev_segs + main_segs, 'timescale': 90000}], 'audio': []},
            'parts': [
                {'role': 'prev', 't0': 1798473000.313, 'tracks': {'video': [{'segments': prev_segs, 'timescale': 90000}]}},
                {'role': 'main', 't0': 1798473900.313, 'tracks': {'video': [{'segments': main_segs, 'timescale': 90000}]}},
            ],
        }
        self._populate_session(sid, f'hls:archive-vod:4044:{SCHED_ID}', hls_extra={'t0': 1798473900.313}, hls_cache=hls_cache)
        client = self._make_app().test_client()
        data = client.get(f'/hls/{sid}/adbreaks').get_json()
        self.assertEqual(data['kind'], 'archive-vod')
        self.assertEqual(len(data['adBreaks']), 2)
        self.assertAlmostEqual(data['adBreaks'][0]['start'], 300.0 + (1798473925.0 - (main_segs[0][2] / 90000)), delta=0.01)

    def test_unknown_session_and_disabled_flag(self):
        client = self._make_app().test_client()
        missing = client.get('/hls/' + ('d' * 32) + '/adbreaks')
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.get_json()['adBreaks'], [])

        with patch.dict(os.environ, {'MAGIO_AD_BREAKS': '0'}):
            disabled = client.get('/hls/' + ('a' * 32) + '/adbreaks')
            self.assertEqual(disabled.status_code, 200)
            self.assertFalse(disabled.get_json()['enabled'])
            self.assertEqual(disabled.headers['Access-Control-Allow-Origin'], '*')

    def test_endpoint_exposes_uncertain_flag_only_for_null_skip_blocks(self):
        payload = make_payload()
        payload['adBlocks'].append({
            'id': 13505135,
            'adStartTimeUTC': '2026-12-28T17:10:00.000Z',
            'adSkipTimeUTC': None,
            'adEndTimeUTC': '2026-12-28T17:13:12.000Z',
        })
        self.http.get.return_value = self._response(200, payload)
        sid = 'e' * 32
        self._populate_session(sid, f'hls:archive:4044:{SCHED_ID}', hls_extra={'t0': 1798473900.313})
        client = self._make_app().test_client()
        data = client.get(f'/hls/{sid}/adbreaks').get_json()
        self.assertEqual(len(data['adBreaks']), 3)
        self.assertNotIn('uncertain', data['adBreaks'][0])
        self.assertNotIn('uncertain', data['adBreaks'][1])
        self.assertTrue(data['adBreaks'][2]['uncertain'])


if __name__ == '__main__':
    unittest.main()
