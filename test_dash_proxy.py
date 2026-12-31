import gzip
import threading
import json
import os
import re
import struct
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import urljoin, urlsplit

import requests
from flask import Flask, redirect

import dash_proxy as proxy
from diagnostics import Diagnostics


def moof(base_media_decode_time):
    """A moof box whose single traf carries a version 1 tfdt."""
    tfdt = struct.pack('>I4sB3sQ', 20, b'tfdt', 1, b'\0\0\0', base_media_decode_time)
    traf = struct.pack('>I4s', 8 + len(tfdt), b'traf') + tfdt
    return struct.pack('>I4s', 8 + len(traf), b'moof') + traf


def tfdt_of(segment):
    return struct.unpack('>Q', segment[28:36])[0]


class ArchiveTimelineTests(unittest.TestCase):
    def test_epoch_timeline_rescaling_preserves_time_and_original_segment_urls(self):
        original = 17929026003610000
        content = f'''<MPD type="static"><Period><AdaptationSet><SegmentTemplate timescale="10000000"
            presentationTimeOffset="{original}" media="v-$Time$.m4s" initialization="init.mp4">
            <SegmentTimeline><S t="{original}" d="40000000" r="224"/><S d="20000000"/></SegmentTimeline>
            </SegmentTemplate></AdaptationSet></Period></MPD>'''
        root = ET.fromstring(proxy._rewrite_manifest(content, 'https://cdn.test/manifest.mpd', 'https://proxy.test/seg/', []))
        template = root.find('.//SegmentTemplate')
        self.assertEqual(template.get('timescale'), '1000000')
        self.assertEqual(int(template.get('presentationTimeOffset')) * 10, original)
        segment = template.find('SegmentTimeline/S')
        self.assertLess(int(segment.get('t')) * 1000, 2**63)
        self.assertEqual(int(segment.get('d')), 4000000)
        self.assertEqual(segment.get('r'), '224')
        self.assertEqual(template.get('media').replace('$Time$', segment.get('t')), f'v-{original}.m4s')

    def test_dynamic_timeline_and_inexact_or_formatted_templates_are_preserved(self):
        for kind, timestamp, media in [('dynamic', 17929026003610000, 'v-$Time$.m4s'),
                                        ('static', 17929026003610001, 'v-$Time$.m4s'),
                                        ('static', 17929026003610000, 'v-$Time%019d$.m4s')]:
            content = f'''<MPD type="{kind}"><Period><SegmentTemplate timescale="10000000"
                presentationTimeOffset="{timestamp}" media="{media}">
                <SegmentTimeline><S t="{timestamp}" d="40000000"/></SegmentTimeline>
                </SegmentTemplate></Period></MPD>'''
            root = ET.fromstring(proxy._rewrite_manifest(content, 'https://cdn.test/manifest.mpd', 'https://proxy.test/seg/', []))
            template = root.find('.//SegmentTemplate')
            self.assertEqual(template.get('timescale'), '10000000')
            self.assertEqual(template.get('media'), media)


class LiveManifestTests(unittest.TestCase):
    def test_live_manifest_reports_the_best_source_and_bounds_only_advertised_fragments(self):
        content = '''<MPD type="dynamic"><Period>
            <AdaptationSet><Representation id="low" height="270" bandwidth="300000"/>
            <Representation id="high" height="1080" bandwidth="5000000"/></AdaptationSet>
            <AdaptationSet contentType="audio"><SegmentTemplate media="Fragments(audio=$Time$)">
            <SegmentTimeline><S t="100" d="4" r="1"/><S d="5"/></SegmentTimeline>
            </SegmentTemplate><Representation id="slk"/></AdaptationSet></Period></MPD>'''
        windows = {}
        result = ET.fromstring(proxy._rewrite_manifest(content, 'https://cdn.test/live.mpd', 'https://proxy.test/seg/', [], windows, prefer_best=True))
        self.assertEqual([r.get('id') for r in result.findall('.//Representation')], ['high', 'slk'])
        self.assertEqual(windows, {'audio': 108})
        self.assertEqual(result.find('.//S').get('t'), '100')

    def test_archive_representations_and_timelines_are_not_filtered(self):
        content = '''<MPD type="static"><Period><AdaptationSet>
            <Representation id="low" height="270"/><Representation id="high" height="1080"/>
            </AdaptationSet></Period></MPD>'''
        windows = {}
        result = ET.fromstring(proxy._rewrite_manifest(content, 'https://cdn.test/archive.mpd', 'https://proxy.test/seg/', [], windows, prefer_best=True))
        self.assertEqual(len(result.findall('.//Representation')), 2)
        self.assertEqual(windows, {})


    def test_live_timeline_near_60s_is_trimmed_uniformly_and_preserves_live_window(self):
        content = '''<MPD type="dynamic"><Period>
            <AdaptationSet contentType="video"><SegmentTemplate timescale="10000000" media="Fragments(video=$Time$)">
            <SegmentTimeline><S t="17950752063860000" d="100000000" r="5"/></SegmentTimeline>
            </SegmentTemplate><Representation id="v"/></AdaptationSet>
            <AdaptationSet contentType="audio"><SegmentTemplate timescale="48000" media="Fragments(audio=$Time$)">
            <SegmentTimeline><S t="86163609906976" d="480256"/><S d="479232"/><S d="480256" r="2"/><S d="479232"/></SegmentTimeline>
            </SegmentTemplate><Representation id="a"/></AdaptationSet></Period></MPD>'''
        windows = {}
        root = ET.fromstring(proxy._rewrite_manifest(content, 'https://cdn.test/live.mpd', 'https://proxy.test/seg/', [], windows))
        video_s = root.findall('.//AdaptationSet[@contentType="video"]//SegmentTimeline/S')
        audio_s = root.findall('.//AdaptationSet[@contentType="audio"]//SegmentTimeline/S')
        self.assertEqual(len(video_s), 4)
        self.assertEqual(len(audio_s), 4)
        self.assertEqual(int(video_s[0].get('t')), 17950752263860000)
        self.assertEqual(int(audio_s[0].get('t')), 86163609906976 + 480256 + 479232)
        self.assertEqual(windows['video'], 17950752563860000)
        self.assertEqual(windows['audio'], 86163609906976 + 480256 * 4 + 479232)

    def test_live_timeline_addressed_by_number_is_not_trimmed(self):
        content = '''<MPD type="dynamic"><Period>
            <AdaptationSet contentType="video"><SegmentTemplate timescale="1000" startNumber="7" media="seg-$Number$.m4s">
            <SegmentTimeline><S t="0" n="7" d="10000" r="5"/></SegmentTimeline>
            </SegmentTemplate><Representation id="v"/></AdaptationSet></Period></MPD>'''
        root = ET.fromstring(proxy._rewrite_manifest(content, 'https://cdn.test/live.mpd', 'https://proxy.test/seg/', []))
        segments = root.findall('.//SegmentTimeline/S')
        self.assertEqual([s.attrib for s in segments], [{'t': '0', 'n': '7', 'd': '10000', 'r': '5'}])

    def test_short_live_timeline_under_55s_is_not_trimmed(self):
        content = '''<MPD type="dynamic"><Period>
            <AdaptationSet contentType="video"><SegmentTemplate timescale="10000000" media="Fragments(video=$Time$)">
            <SegmentTimeline><S t="100000000" d="100000000" r="3"/></SegmentTimeline>
            </SegmentTemplate><Representation id="v"/></AdaptationSet></Period></MPD>'''
        root = ET.fromstring(proxy._rewrite_manifest(content, 'https://cdn.test/live.mpd', 'https://proxy.test/seg/', []))
        video_s = root.findall('.//SegmentTimeline/S')
        self.assertEqual(len(video_s), 1)
        self.assertEqual(video_s[0].get('r'), '3')

    START_OVER = '''<MPD type="dynamic" minimumUpdatePeriod="PT10S"><Period>
            <AdaptationSet contentType="video"><SegmentTemplate timescale="10000000" media="Fragments(video=$Time$)">
            <SegmentTimeline><S t="100000000" d="100000000" r="19"/></SegmentTimeline>
            </SegmentTemplate><Representation id="v"/></AdaptationSet></Period></MPD>'''

    def test_long_live_timeline_is_still_trimmed(self):
        root = ET.fromstring(proxy._rewrite_manifest(self.START_OVER, 'https://cdn.test/live.mpd', 'https://proxy.test/seg/', []))
        self.assertEqual(root.get('type'), 'dynamic')
        self.assertEqual(len(root.findall('.//SegmentTimeline/S')), 4)

    def test_start_over_becomes_static_vod(self):
        root = ET.fromstring(proxy._rewrite_manifest(self.START_OVER, 'https://cdn.test/live.mpd', 'https://proxy.test/seg/', [], live=False))
        self.assertEqual(root.get('type'), 'static')
        self.assertEqual(root.get('mediaPresentationDuration'), 'PT200.000S')
        self.assertIsNone(root.get('minimumUpdatePeriod'))
        video_s = root.findall('.//SegmentTimeline/S')
        self.assertEqual(len(video_s), 1)
        self.assertEqual(video_s[0].get('r'), '19')


class DashProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class CDN(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def handle(self):
                try:
                    super().handle()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                cls.requests.append((self.path, self.headers))
                cls.connections.append(self.client_address)
                if self.path == '/start.mpd':
                    self.send_response(302)
                    self.send_header('Location', '/live/manifest.mpd')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                if self.path == '/live/manifest.mpd':
                    status, body = cls.manifest_status, cls.manifest.encode()
                    headers = {'Content-Type': 'application/dash+xml', 'Set-Cookie': 'CDNAuth=ok; Path=/'}
                elif self.path == '/cookies':
                    status, body = 200, self.headers.get('Cookie', '').encode()
                    headers = {'Set-Cookie': 'private=first; Path=/'}
                elif self.path == '/live/rejected.m4s':
                    status, body, headers = 403, b'', {}
                elif self.path == '/live/missing.m4s':
                    status, body, headers = 404, b'', {}
                elif self.headers.get('Cookie') != 'CDNAuth=ok':
                    status, body, headers = 403, b'', {}
                elif self.path.startswith('/live/hls/init_'):
                    status, headers = 200, {'Content-Type': 'video/mp4'}
                    body = b'\x00\x00\x00\x08ftyp'
                elif self.path.startswith('/live/hls/'):
                    status, headers = 200, {'Content-Type': 'video/mp4'}
                    body = moof(int(self.path.split('_')[1].split('.')[0])) + b'mdat-payload'
                elif self.headers.get('Range') == 'bytes=2-5':
                    status, body = 206, b'2345'
                    headers = {'Content-Type': 'video/mp4', 'Content-Range': 'bytes 2-5/10', 'Accept-Ranges': 'bytes', 'ETag': '"segment"'}
                else:
                    status, body, headers = 200, b'0123456789', {'Content-Type': 'video/mp4'}
                    if self.path == '/live/large.m4s':
                        body = b'x' * 262144
                    elif self.path in ('/live/close.m4s', '/live/broken.m4s'):
                        headers['Connection'] = 'close'
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header('Content-Length', str(len(body) + (1 if self.path == '/live/broken.m4s' else 0)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *_):
                pass

        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), CDN)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.cdn = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        proxy.CDN_ADAPTER.close()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        type(self).requests = []
        type(self).connections = []
        type(self).manifest = '<MPD><Period><AdaptationSet><SegmentTemplate media="fragment.m4s"/></AdaptationSet></Period></MPD>'
        type(self).manifest_status = 200
        proxy.SEGMENT_SESSIONS.clear()
        proxy.CHANNEL_SESSIONS.clear()
        proxy.CHANNEL_LOCKS.clear()
        proxy.HLS_CACHE.clear()
        proxy.SEGMENT_CACHE.clear()
        self.now = 1000
        self.wall = 1700000000
        clock = patch.object(proxy, 'time', SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.wall, sleep=lambda _: None))
        clock.start()
        self.addCleanup(clock.stop)
        self.stream = SimpleNamespace(url=self.cdn + '/start.mpd', manifest_type='mpd', user_agent='Magio review')
        self.stream_info = Mock(side_effect=lambda: self.stream)
        self.app = Flask(__name__)
        self.app.extensions['diagnostics'] = Diagnostics()
        self.app.register_blueprint(proxy.dash_proxy)
        self.app.add_url_rule('/channel/<channel>', view_func=lambda channel: proxy.proxy_manifest(self.stream_info, 'http://proxy.test/', channel))
        self.app.add_url_rule('/hls-master/<channel>', 'hls_master', view_func=lambda channel: proxy.proxy_hls_master(self.stream_info, 'http://proxy.test/', channel))
        self.app.register_error_handler(404, lambda error: redirect('/'))
        self.client = self.app.test_client()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.cache_path = Path(self.directory.name) / 'dash-sessions.json'
        self.cache_context = ['account', 'OTT_STB', 'device', 'p4']

    def restart_cache(self, context=None):
        proxy.SEGMENT_SESSIONS.clear()
        proxy.CHANNEL_SESSIONS.clear()
        proxy.CHANNEL_LOCKS.clear()
        proxy.CDN_ADAPTER.close()
        self.now = 0
        self.wall += 3
        proxy.init_session_cache(self.app, self.cache_path, context or self.cache_context)

    def manifest_root(self):
        response = self.client.get('/channel/1')
        self.assertEqual(response.status_code, 200)
        return ET.fromstring(response.data)

    def segment_path(self):
        root = self.manifest_root()
        base = root.find('BaseURL').text
        media = root.find('Period/AdaptationSet/SegmentTemplate').get('media')
        return urlsplit(urljoin(base, media)).path

    def test_relative_segment_uses_final_manifest_url_and_cookies(self):
        path = self.segment_path()
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b'0123456789')
        upstream_path, headers = self.requests[-1]
        self.assertEqual(upstream_path, '/live/fragment.m4s')
        self.assertEqual(headers['Cookie'], 'CDNAuth=ok')
        self.assertEqual(headers['User-Agent'], 'Magio review')

    def test_unadvertised_live_fragment_is_not_served_until_the_manifest_advances(self):
        type(self).manifest = '''<MPD type="dynamic"><Period><AdaptationSet>
            <SegmentTemplate media="Fragments(audio=$Time$)"><SegmentTimeline><S t="100" d="4" r="2"/>
            </SegmentTimeline></SegmentTemplate></AdaptationSet></Period></MPD>'''
        root = self.manifest_root()
        path = urlsplit(root.find('BaseURL').text).path + 'Fragments(audio=112)'
        count = len(self.requests)
        with patch.object(proxy.time, 'sleep', create=True):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(len(self.requests), count)
        self.assertEqual(response.headers['Retry-After'], '1')
        type(self).manifest = self.manifest.replace('t="100"', 't="104"')
        self.now += 3
        self.manifest_root()
        self.assertEqual(self.client.get(path).status_code, 200)

    def test_best_representation_uses_a_separate_manifest_but_reuses_the_cdn_session(self):
        type(self).manifest = '''<MPD type="dynamic"><Period><AdaptationSet>
            <Representation height="270"/><Representation height="1080"/>
            </AdaptationSet></Period></MPD>'''
        original = self.manifest_root()
        best = ET.fromstring(self.client.get('/channel/1?quality=best').data)
        self.assertEqual(len(original.findall('.//Representation')), 2)
        self.assertEqual([r.get('height') for r in best.findall('.//Representation')], ['1080'])
        self.assertNotEqual(original.find('BaseURL').text, best.find('BaseURL').text)
        self.assertEqual(self.stream_info.call_count, 1)
        self.assertEqual(len(self.manifest_root().findall('.//Representation')), 2)

    def test_quality_defaults_to_all_and_rejects_invalid_values_before_fetching(self):
        type(self).manifest = '''<MPD type="dynamic"><Period><AdaptationSet>
            <Representation height="270"/><Representation height="1080"/>
            </AdaptationSet></Period></MPD>'''
        invalid = self.client.get('/channel/1?quality=unknown')
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json['supported'], ['all', 'best'])
        self.stream_info.assert_not_called()
        self.assertEqual(self.requests, [])
        original = self.manifest_root()
        best = ET.fromstring(self.client.get('/channel/1?quality=best').data)
        full = ET.fromstring(self.client.get('/channel/1?quality=all').data)
        self.assertEqual([r.get('height') for r in best.findall('.//Representation')], ['1080'])
        self.assertEqual([r.get('height') for r in full.findall('.//Representation')], ['270', '1080'])
        self.assertEqual(original.find('BaseURL').text, full.find('BaseURL').text)
        self.assertNotEqual(original.find('BaseURL').text, best.find('BaseURL').text)
        self.assertEqual(self.stream_info.call_count, 1)

    def test_other_public_urls_reuse_the_freshest_source_without_filtering_the_full_manifest(self):
        type(self).manifest = '''<MPD type="dynamic"><Period><AdaptationSet>
            <Representation height="270"/><Representation height="1080"/>
            </AdaptationSet></Period></MPD>'''
        self.manifest_root()
        stale = proxy.SEGMENT_SESSIONS[proxy.CHANNEL_SESSIONS[('1', 'http://proxy.test/')]]
        self.now += proxy.SEGMENT_SESSION_TTL_SECONDS + 1
        with self.app.test_request_context('/best?quality=best'):
            best = ET.fromstring(proxy.proxy_manifest(self.stream_info, 'http://native.test', '1').data)
        stale['manifest_url'] = self.cdn + '/live/rejected.m4s'
        with self.app.test_request_context('/playlist'):
            full = ET.fromstring(proxy.proxy_manifest(self.stream_info, 'http://playlist.test', '1').data)
        self.assertEqual(self.stream_info.call_count, 1)
        self.assertEqual([r.get('height') for r in best.findall('.//Representation')], ['1080'])
        self.assertEqual([r.get('height') for r in full.findall('.//Representation')], ['270', '1080'])
        self.assertNotEqual(best.find('BaseURL').text, full.find('BaseURL').text)
        self.assertNotIn('/live/rejected.m4s', [path for path, _ in self.requests])

    def test_xtream_live_requires_the_same_explicit_quality_and_preserves_audio(self):
        from client import Channel
        from xtream import init_xtream

        type(self).manifest = '''<MPD type="dynamic"><Period>
            <AdaptationSet><Representation id="low" height="270" bandwidth="300000"/>
            <Representation id="high" height="1080" bandwidth="3000000"/>
            <Representation id="best" height="1080" bandwidth="5000000"/></AdaptationSet>
            <AdaptationSet contentType="audio"><Representation id="slk"/></AdaptationSet>
            <AdaptationSet contentType="audio"><Representation id="eng"/></AdaptationSet>
            </Period></MPD>'''
        channel = Channel()
        channel.id, channel.name, channel.logo, channel.archive_days = '1', 'Fixture', '', 0
        magio = Mock()
        magio.channels.return_value = [channel]
        magio.channel_stream_info = self.stream_info
        with patch.dict(os.environ, XTREAM_USERNAME='test', XTREAM_PASSWORD='secret', XTREAM_PUBLIC_URL='http://proxy.test/'):
            init_xtream(self.app, magio, self.directory.name, self.cache_context)
            original = self.manifest_root()
            full = ET.fromstring(self.client.get('/live/test/secret/1.mpd').data)
            best = ET.fromstring(self.client.get('/live/test/secret/1.mpd?quality=best').data)
            self.assertEqual(self.client.get('/live/test/secret/1.mpd?quality=invalid').status_code, 400)
            self.assertEqual(len(ET.fromstring(self.client.get('/channel/1?quality=all').data).findall('.//Representation')), 5)
        self.assertEqual([r.get('id') for r in original.findall('.//Representation')], ['low', 'high', 'best', 'slk', 'eng'])
        self.assertEqual([r.get('id') for r in full.findall('.//Representation')], ['low', 'high', 'best', 'slk', 'eng'])
        self.assertEqual([r.get('id') for r in best.findall('.//Representation')], ['best', 'slk', 'eng'])
        self.assertEqual(self.stream_info.call_count, 1)

    def test_manifest_and_segments_reuse_one_cdn_connection(self):
        path = self.segment_path()
        for _ in range(3):
            self.assertEqual(self.client.get(path).data, b'0123456789')
        self.assertEqual(len(set(self.connections)), 1)

    def test_pooled_connections_do_not_share_request_cookies(self):
        for channel in ('first', 'second'):
            with proxy._CDNSession() as session:
                with session.get(self.cdn + '/cookies', cookies={'channel': channel}, timeout=2) as response:
                    self.assertEqual(response.text, 'channel=' + channel)
        self.assertEqual(len(set(self.connections)), 1)

    def test_parallel_requests_keep_their_own_cookies(self):
        def request_cookie(channel):
            with proxy._CDNSession() as session:
                with session.get(self.cdn + '/cookies', cookies={'channel': channel}, timeout=2) as response:
                    return response.text

        channels = ['first', 'second'] * 4
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(request_cookie, channels))
        self.assertEqual(results, ['channel=' + channel for channel in channels])

    def test_closed_cdn_connection_is_replaced(self):
        path = self.segment_path()
        self.assertEqual(self.client.get(path.replace('fragment.m4s', 'close.m4s')).data, b'0123456789')
        previous = self.connections[-1]
        self.assertEqual(self.client.get(path).data, b'0123456789')
        self.assertNotEqual(previous, self.connections[-1])

    def test_aborted_stream_does_not_reuse_unread_cdn_bytes(self):
        path = self.segment_path()
        response = self.client.get(path.replace('fragment.m4s', 'large.m4s'), buffered=False)
        response.close()
        previous = self.connections[-1]
        self.assertEqual(self.client.get(path).data, b'0123456789')
        self.assertNotEqual(previous, self.connections[-1])

    def test_byte_ranges_and_response_headers_are_preserved(self):
        response = self.client.get(self.segment_path(), headers={'Range': 'bytes=2-5', 'If-Range': '"segment"'})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.data, b'2345')
        self.assertEqual(response.headers['Content-Range'], 'bytes 2-5/10')
        self.assertEqual(response.headers['Content-Length'], '4')
        self.assertEqual(response.headers['Accept-Ranges'], 'bytes')
        self.assertEqual(response.headers['ETag'], '"segment"')
        self.assertEqual(self.requests[-1][1]['If-Range'], '"segment"')

    def test_live_manifest_refresh_keeps_session_and_reuses_stream_url(self):
        first = self.client.get('/channel/1').data
        self.assertEqual(self.client.get('/channel/1').data, first)
        self.assertEqual(len(self.requests), 2)
        self.now += 4
        type(self).manifest = '<MPD publishTime="updated"><Period/></MPD>'
        updated = self.client.get('/channel/1').data
        self.assertNotEqual(first, updated)
        self.assertEqual(ET.fromstring(first).find('BaseURL').text, ET.fromstring(updated).find('BaseURL').text)
        self.assertEqual(self.stream_info.call_count, 1)
        self.assertEqual(self.requests[-1][0], '/live/manifest.mpd')
        self.assertEqual(self.requests[-1][1]['Cookie'], 'CDNAuth=ok')
        counters = self.app.extensions['diagnostics'].snapshot()['counters']
        self.assertEqual(counters['sessions_created'], 1)
        self.assertEqual(counters['session_cache_hits'], 2)
        self.assertEqual(counters['manifest_cache_hits'], 1)

    def test_simultaneous_players_share_one_channel_session(self):
        def open_channel(_):
            with self.app.test_client() as client:
                return client.get('/channel/1').data

        with ThreadPoolExecutor(max_workers=2) as pool:
            manifests = list(pool.map(open_channel, range(2)))
        self.assertEqual(manifests[0], manifests[1])
        self.assertEqual(self.stream_info.call_count, 1)

    def test_failed_cached_manifest_refresh_requests_a_fresh_stream_url(self):
        first = self.manifest_root().find('BaseURL').text
        self.now += 4
        with patch.object(proxy.requests.Session, 'get', side_effect=requests.ConnectionError):
            self.assertEqual(self.client.get('/channel/1').status_code, 502)
        self.assertEqual(self.stream_info.call_count, 2)
        recovered = self.manifest_root().find('BaseURL').text
        self.assertNotEqual(first, recovered)

    def test_active_session_survives_cleanup_after_an_hour(self):
        path = self.segment_path()
        for _ in range(3):
            self.now += 1700
            response = self.client.get(path)
            self.assertEqual(response.data, b'0123456789')
            self.assertEqual(self.client.get('/channel/2').status_code, 200)
        self.assertEqual(self.client.get(path).status_code, 200)

    def test_expired_and_unknown_sessions_return_errors_without_redirects(self):
        path = self.segment_path()
        self.now += 1801
        response = self.client.get(path)
        self.assertEqual(response.status_code, 410)
        self.assertNotIn('Location', response.headers)
        self.assertEqual(self.client.get(path).status_code, 410)

    def test_cleanup_removes_idle_sessions_only(self):
        self.segment_path()
        self.now += proxy.STALE_SESSION_RETENTION_SECONDS + 1801
        self.segment_path()
        self.assertEqual(len(proxy.SEGMENT_SESSIONS), 1)

    def test_idle_session_is_revalidated_before_requesting_magio(self):
        path = self.segment_path()
        self.now += 1801
        self.stream_info.side_effect = AssertionError('Magio must not be contacted')
        type(self).manifest = '<MPD publishTime="revalidated"><Period/></MPD>'
        response = self.client.get('/channel/1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ET.fromstring(response.data).get('publishTime'), 'revalidated')
        self.assertEqual(self.client.get(path).data, b'0123456789')
        self.assertEqual(self.stream_info.call_count, 1)

    def test_idle_candidate_survives_restart_without_renewing_its_expiration(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        path = self.segment_path()
        self.now += 3600
        self.wall += 3600
        with self.app.app_context():
            proxy._persist_sessions(force=True)
        self.restart_cache()
        self.assertEqual(proxy.session_counts()['valid_sessions'], 0)
        self.assertEqual(self.client.get(path).status_code, 410)
        self.stream_info.reset_mock()
        self.assertEqual(self.segment_path(), path)
        self.stream_info.assert_not_called()

    def test_candidates_older_than_retention_are_not_restored(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        self.segment_path()
        self.wall += proxy.STALE_SESSION_RETENTION_SECONDS + 1801
        self.restart_cache()
        self.assertFalse(proxy.SEGMENT_SESSIONS)
        self.assertFalse(proxy.CHANNEL_SESSIONS)

    def test_nested_absolute_base_url_stays_on_proxy(self):
        type(self).manifest = f'<MPD><Period><BaseURL>{self.cdn}/video/</BaseURL><AdaptationSet><SegmentTemplate media="fragment.m4s"/></AdaptationSet></Period></MPD>'
        root = self.manifest_root()
        base = urljoin(root.find('BaseURL').text, root.find('Period/BaseURL').text)
        path = urlsplit(urljoin(base, 'fragment.m4s'))
        self.assertEqual(path.netloc, 'proxy.test')
        response = self.client.get(path.path)
        self.assertEqual(response.data, b'0123456789')
        self.assertEqual(self.requests[-1][0], '/video/fragment.m4s')

    def test_inherited_template_keeps_representation_relative_base(self):
        type(self).manifest = '<MPD><Period><BaseURL>../media/</BaseURL><AdaptationSet><SegmentTemplate media="fragment.m4s"/><Representation><BaseURL>video/</BaseURL></Representation></AdaptationSet></Period></MPD>'
        root = self.manifest_root()
        base = root.find('Period/AdaptationSet/Representation/BaseURL').text
        response = self.client.get(urlsplit(urljoin(base, 'fragment.m4s')).path)
        self.assertEqual(response.data, b'0123456789')
        self.assertEqual(self.requests[-1][0], '/media/video/fragment.m4s')

    def test_absolute_template_preserves_placeholders_and_query(self):
        type(self).manifest = f'<MPD><Period><AdaptationSet><SegmentTemplate media="{self.cdn}/video/$Number%05d$.m4s?token=a&amp;quality=high"/></AdaptationSet></Period></MPD>'
        root = self.manifest_root()
        media = root.find('Period/AdaptationSet/SegmentTemplate').get('media')
        self.assertIn('$Number%05d$', media)
        self.assertEqual(urlsplit(media).netloc, 'proxy.test')
        url = urlsplit(media.replace('$Number%05d$', '00001'))
        response = self.client.get(url.path + '?' + url.query)
        self.assertEqual(response.data, b'0123456789')
        self.assertEqual(self.requests[-1][0], '/video/00001.m4s?token=a&quality=high')

    def test_namespaced_manifest_and_live_refresh_location(self):
        type(self).manifest = f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Location>{self.cdn}/live/manifest.mpd</Location><Period/></MPD>'
        response = self.client.get('/channel/1')
        self.assertIn(b'<MPD ', response.data)
        root = self.manifest_root()
        ns = '{urn:mpeg:dash:schema:mpd:2011}'
        self.assertIsNotNone(root.find(ns + 'BaseURL'))
        self.assertIsNone(root.find(ns + 'Location'))

    def test_unsupported_manifests_fall_back_without_leaking_sessions(self):
        for manifest in ('invalid XML', '<html/>', '<MPD><BaseURL>a/</BaseURL><BaseURL>b/</BaseURL></MPD>', '<MPD><SegmentTemplate media="/video/$Number$.m4s"/></MPD>'):
            with self.subTest(manifest=manifest):
                type(self).manifest = manifest
                response = self.client.get('/channel/1')
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers['Location'], self.stream.url)
                self.assertFalse(proxy.SEGMENT_SESSIONS)

    def test_hls_is_redirected_without_fetching_manifest(self):
        self.stream.manifest_type = 'm3u'
        response = self.client.get('/channel/1')
        self.assertEqual(response.status_code, 303)
        self.assertFalse(self.requests)

    def test_upstream_failure_returns_bad_gateway(self):
        path = self.segment_path()
        with patch.object(proxy._CDNSession, 'get', side_effect=requests.ConnectionError):
            self.assertEqual(self.client.get(path).status_code, 502)

    def test_disconnect_closes_upstream_response(self):
        path = self.segment_path()
        upstream = Mock(status_code=200, headers={'Content-Type': 'video/mp4'})
        upstream.iter_content.return_value = iter((b'first chunk', b'second chunk'))
        with patch.object(proxy._CDNSession, 'get', return_value=upstream):
            response = self.client.get(path, buffered=False)
            response.close()
        upstream.close.assert_called()

    def test_invalid_origin_is_rejected(self):
        path = self.segment_path().replace('/0/', '/999/')
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_restart_restores_sessions_without_magio_and_fetches_a_current_manifest(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        path = self.segment_path()
        self.stream_info.reset_mock()
        self.stream_info.side_effect = requests.HTTPError('Magio API unavailable')
        self.restart_cache()
        type(self).manifest = '<MPD publishTime="after-restart"><Period><AdaptationSet><SegmentTemplate media="fragment.m4s"/></AdaptationSet></Period></MPD>'
        self.assertEqual(self.client.get(path).data, b'0123456789')
        response = self.client.get('/channel/1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ET.fromstring(response.data).get('publishTime'), 'after-restart')
        self.assertEqual(self.segment_path(), path)
        self.assertEqual(self.requests[-1][1]['Cookie'], 'CDNAuth=ok')
        self.stream_info.assert_not_called()

    def test_start_over_stays_static_after_restart(self):
        type(self).manifest = LiveManifestTests.START_OVER
        self.stream.live = False
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        self.assertEqual(self.manifest_root().get('type'), 'static')
        self.stream_info.side_effect = requests.HTTPError('Magio API unavailable')
        self.restart_cache()
        self.assertEqual(self.manifest_root().get('type'), 'static')

    def test_cookie_domains_paths_security_and_expiration_survive_restart(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        self.segment_path()
        jar = next(iter(proxy.SEGMENT_SESSIONS.values()))['cookies']
        jar.set_cookie(requests.cookies.create_cookie('private', 'video', domain='127.0.0.1', path='/video/', expires=self.wall + 600, rest={'HttpOnly': None, 'SameSite': 'Strict'}))
        jar.set_cookie(requests.cookies.create_cookie('private', 'live', domain='127.0.0.1', path='/live/'))
        jar.set_cookie(requests.cookies.create_cookie('private', 'other', domain='other.test', path='/'))
        jar.set_cookie(requests.cookies.create_cookie('secure', 'secret', domain='127.0.0.1', path='/', secure=True))
        expected = [dict(cookie.__dict__) for cookie in jar]
        with self.app.app_context():
            proxy._persist_sessions(force=True)
        self.restart_cache()
        restored = next(iter(proxy.SEGMENT_SESSIONS.values()))['cookies']
        self.assertEqual([dict(cookie.__dict__) for cookie in restored], expected)
        with requests.Session() as session:
            session.cookies.update(restored)
            headers = session.prepare_request(requests.Request('GET', self.cdn + '/live/fragment.m4s')).headers
        self.assertEqual(set(headers['Cookie'].split('; ')), {'CDNAuth=ok', 'private=live'})

    def test_restart_does_not_extend_the_saved_expiration(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        path = self.segment_path()
        self.wall += 1700
        self.restart_cache()
        self.now += 100
        self.assertEqual(self.client.get(path).status_code, 410)
        self.stream_info.reset_mock()
        self.assertEqual(self.segment_path(), path)
        self.stream_info.assert_not_called()

    def test_segment_activity_is_saved_without_writing_every_fragment(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        path = self.segment_path()
        saved = self.cache_path.read_bytes()
        self.now += 29
        self.wall += 29
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.cache_path.read_bytes(), saved)
        self.now += 1
        self.wall += 1
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertNotEqual(self.cache_path.read_bytes(), saved)
        self.wall += 1790
        self.restart_cache()
        self.assertEqual(self.client.get(path).status_code, 200)

    def test_cache_is_scoped_to_account_device_and_stream_profile(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        self.segment_path()
        for index in range(len(self.cache_context)):
            context = list(self.cache_context)
            context[index] = 'different'
            self.restart_cache(context)
            self.assertFalse(proxy.CHANNEL_SESSIONS)
            self.assertFalse(proxy.SEGMENT_SESSIONS)

    def test_rejected_restored_session_is_removed_before_requesting_magio(self):
        for status, manifest in ((403, '<MPD/>'), (404, '<MPD/>'), (200, '<html/>')):
            with self.subTest(status=status, manifest=manifest):
                proxy.SEGMENT_SESSIONS.clear()
                proxy.CHANNEL_SESSIONS.clear()
                type(self).manifest_status = 200
                type(self).manifest = '<MPD/>'
                self.stream_info.side_effect = lambda: self.stream
                proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
                self.manifest_root()
                self.restart_cache()
                type(self).manifest_status = status
                type(self).manifest = manifest
                self.stream_info.reset_mock()
                self.stream_info.side_effect = requests.HTTPError('Magio API unavailable')
                self.app.testing = True
                with self.assertLogs(self.app.logger, level='WARNING'), self.assertRaises(requests.HTTPError):
                    self.client.get('/channel/1')
                self.stream_info.assert_called_once()
                self.assertEqual(json.loads(self.cache_path.read_text())['channels'], [])
                self.restart_cache()
                self.requests.clear()
                with self.assertRaises(requests.HTTPError):
                    self.client.get('/channel/1')
                self.assertFalse(self.requests)

    def test_segment_auth_rejection_invalidates_cache_but_missing_fragment_does_not(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        path = self.segment_path()
        self.assertEqual(self.client.get(path.replace('fragment.m4s', 'missing.m4s')).status_code, 404)
        self.assertTrue(json.loads(self.cache_path.read_text())['channels'])
        self.assertEqual(self.client.get(path.replace('fragment.m4s', 'rejected.m4s')).status_code, 403)
        self.assertEqual(json.loads(self.cache_path.read_text())['channels'], [])
        self.restart_cache()
        self.stream_info.reset_mock()
        self.assertNotEqual(self.segment_path(), path)
        self.stream_info.assert_called_once()

    def test_corrupt_cache_and_failed_writes_do_not_break_playback(self):
        self.cache_path.write_text('{broken')
        with self.assertLogs(self.app.logger, level='WARNING'):
            proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        path = self.segment_path()
        previous = self.cache_path.read_bytes()
        if os.name != 'nt':
            self.assertEqual(self.cache_path.stat().st_mode & 0o777, 0o600)
        with patch.object(proxy.os, 'replace', side_effect=OSError), self.assertLogs(self.app.logger, level='WARNING'):
            self.assertEqual(self.client.get('/channel/2').status_code, 200)
        self.assertEqual(self.cache_path.read_bytes(), previous)
        self.assertEqual(list(self.cache_path.parent.iterdir()), [self.cache_path])
        self.assertEqual(self.client.get(path).data, b'0123456789')

    def test_parallel_channel_writes_restore_both_sessions(self):
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)

        def open_channel(channel):
            with self.app.test_client() as client:
                return client.get('/channel/' + channel).status_code

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(open_channel, ('1', '2'))), [200, 200])
        self.restart_cache()
        self.stream_info.reset_mock()
        self.stream_info.side_effect = requests.HTTPError('Magio API unavailable')
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(open_channel, ('1', '2'))), [200, 200])
        self.stream_info.assert_not_called()

    def test_cdn_errors_include_http_failures_and_interrupted_segment_bodies(self):
        path = self.segment_path()
        self.assertEqual(self.client.get(path.replace('fragment.m4s', 'rejected.m4s')).status_code, 403)
        with self.assertRaises(requests.RequestException):
            self.client.get(path.replace('fragment.m4s', 'broken.m4s')).get_data()
        snapshot = self.app.extensions['diagnostics'].snapshot()
        self.assertEqual(snapshot['counters']['cdn_requests'], 3)
        self.assertEqual(snapshot['counters']['cdn_errors'], 2)
        self.assertEqual(snapshot['last']['cdn_errors']['error_type'], 'ChunkedEncodingError')

    def hls_manifest(self, video_start, audio_start, kind='dynamic'):
        # Audio starts half a second after video, as epoch-based Magio timelines may.
        type(self).manifest = f'''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="{kind}"><Period>
            <AdaptationSet contentType="video"><Representation id="v" bandwidth="5000000" codecs="avc1">
            <SegmentTemplate timescale="10000000" initialization="hls/init_v.mp4" media="hls/v_$Time$.m4s?token=a%20b%2B">
            <SegmentTimeline><S t="{video_start}" d="40000000" r="2"/></SegmentTimeline></SegmentTemplate>
            </Representation></AdaptationSet>
            <AdaptationSet contentType="audio" lang="slk"><Representation id="a" bandwidth="128000" codecs="mp4a.40.2">
            <SegmentTemplate timescale="48000" initialization="hls/init_a.mp4" media="hls/a_$Time$.m4s">
            <SegmentTimeline><S t="{audio_start}" d="192000" r="2"/></SegmentTimeline></SegmentTemplate>
            </Representation></AdaptationSet></Period></MPD>'''

    def hls_playlist_with_path(self, kind):
        response = self.client.get('/hls-master/1')
        self.assertEqual(response.status_code, 200)
        path = urlsplit(re.search(rf'http://\S+/{kind}/0\.m3u8', response.data.decode())[0]).path
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return path, response.data.decode().splitlines()

    def hls_playlist(self, kind):
        return self.hls_playlist_with_path(kind)[1]

    VIDEO_START = 17000000000000000
    AUDIO_START = 17000000005000000 * 48000 // 10000000

    def test_hls_live_window_keeps_counting_with_one_t0_for_all_tracks(self):
        self.hls_manifest(self.VIDEO_START, self.AUDIO_START)
        v_path, video = self.hls_playlist_with_path('video')
        a_path, audio = self.hls_playlist_with_path('audio')
        sid = v_path.split('/')[2]
        self.assertIn('#EXT-X-MEDIA-SEQUENCE:0', video)
        self.assertFalse(any(line.startswith(('#EXT-X-PLAYLIST-TYPE', '#EXT-X-START')) for line in video))
        self.assertEqual(proxy.SEGMENT_SESSIONS[sid]['hls']['t0'], 1700000000.0)
        v_seg0 = next(line for line in video if line.endswith('.m4s'))
        a_seg0 = next(line for line in audio if line.endswith('.m4s'))
        self.assertEqual(v_seg0, f'0/{self.VIDEO_START}.m4s')
        self.assertEqual(a_seg0, f'0/{self.AUDIO_START}.m4s')
        self.assertEqual(tfdt_of(self.client.get(urljoin(v_path, v_seg0)).get_data()), 0)
        self.assertEqual(tfdt_of(self.client.get(urljoin(a_path, a_seg0)).get_data()), 24000)

        self.hls_manifest(self.VIDEO_START + 40000000, self.AUDIO_START + 192000)
        self.now += proxy.HLS_REFRESH_SECONDS
        v_path, video = self.hls_playlist_with_path('video')
        self.assertIn('#EXT-X-MEDIA-SEQUENCE:1', video)
        self.assertEqual(proxy.SEGMENT_SESSIONS[sid]['hls']['t0'], 1700000000.0)
        v_seg1 = next(line for line in video if line.endswith('.m4s'))
        self.assertEqual(v_seg1, f'0/{self.VIDEO_START + 40000000}.m4s')
        self.assertEqual(tfdt_of(self.client.get(urljoin(v_path, v_seg1)).get_data()), 40000000)

    def test_hls_start_over_is_an_event_from_the_programme_start(self):
        self.stream.live = False
        self.hls_manifest(self.VIDEO_START, self.AUDIO_START)
        video = self.hls_playlist('video')
        self.assertIn('#EXT-X-PLAYLIST-TYPE:EVENT', video)
        self.assertIn('#EXT-X-START:TIME-OFFSET=0.0', video)
        self.assertNotIn('#EXT-X-ENDLIST', video)

        self.hls_manifest(self.VIDEO_START, self.AUDIO_START, 'static')
        self.now += proxy.HLS_REFRESH_SECONDS
        video = self.hls_playlist('video')
        self.assertIn('#EXT-X-PLAYLIST-TYPE:EVENT', video)
        self.assertEqual(video[-1], '#EXT-X-ENDLIST')

    def test_hls_segments_are_rebased_together_and_keep_cdn_queries_verbatim(self):
        self.hls_manifest(self.VIDEO_START, self.AUDIO_START)
        v_path, v_lines = self.hls_playlist_with_path('video')
        a_path, a_lines = self.hls_playlist_with_path('audio')
        self.assertIn('#EXT-X-MAP:URI="0/init.mp4"', v_lines)
        self.assertIn('#EXT-X-MAP:URI="0/init.mp4"', a_lines)
        v_init = self.client.get(urljoin(v_path, '0/init.mp4'))
        a_init = self.client.get(urljoin(a_path, '0/init.mp4'))
        self.assertEqual(v_init.status_code, 200)
        self.assertEqual(a_init.status_code, 200)
        video = self.client.get(urljoin(v_path, next(line for line in v_lines if line.endswith('.m4s')))).get_data()
        audio = self.client.get(urljoin(a_path, next(line for line in a_lines if line.endswith('.m4s')))).get_data()
        self.assertEqual(tfdt_of(video), 0)
        self.assertEqual(tfdt_of(audio), 24000)  # 0.5 s at 48 kHz
        self.assertTrue(video.endswith(b'mdat-payload'))
        self.assertIn(f'/live/hls/v_{self.VIDEO_START}.m4s?token=a%20b%2B', [path for path, _ in self.requests])

    def test_hls_session_survives_restart(self):
        self.stream.live = False
        self.hls_manifest(self.VIDEO_START, self.AUDIO_START)
        v_path, video = self.hls_playlist_with_path('video')
        proxy.init_session_cache(self.app, self.cache_path, self.cache_context)
        with self.app.app_context():
            proxy._persist_sessions(force=True)
        self.restart_cache()
        proxy.HLS_CACHE.clear()
        sid = v_path.split('/')[2]
        seg_rel = next(line for line in video if line.endswith('.m4s'))
        self.assertEqual(seg_rel, f'0/{self.VIDEO_START}.m4s')
        with self.app.test_request_context():
            response = proxy.hls_media_playlist(sid, 'video', 0)
        self.assertIn(b'#EXT-X-PLAYLIST-TYPE:EVENT', response.data)
        self.assertIn(seg_rel.encode(), response.data)
        self.assertNotIn(b'/segproxy/', response.data)

        # Direct segment fetch with cold HLS_CACHE right after restart also reloads the session.
        proxy.HLS_CACHE.clear()
        seg_resp = self.client.get(f'/hls/{sid}/video/0/{self.VIDEO_START}.m4s')
        self.assertEqual(seg_resp.status_code, 200)
        self.assertEqual(tfdt_of(seg_resp.get_data()), 0)

    def test_hls_segments_do_not_wait_for_a_slow_manifest_refresh(self):
        self.stream.live = False
        self.hls_manifest(self.VIDEO_START, self.AUDIO_START)
        path, _ = self.hls_playlist_with_path('video')
        self.now += proxy.HLS_REFRESH_SECONDS
        refreshing, release = threading.Event(), threading.Event()
        load_hls = proxy._load_hls

        def slow_load(*args):
            refreshing.set()
            release.wait(10)
            return load_hls(*args)

        def fetch(url):
            with self.app.test_client() as client:
                response = client.get(url)
                return response.status_code, response.get_data()

        with patch.object(proxy, '_load_hls', slow_load), ThreadPoolExecutor(3) as pool:
            try:
                playlist = pool.submit(fetch, path)
                self.assertTrue(refreshing.wait(3))
                init = pool.submit(fetch, urljoin(path, '0/init.mp4'))
                segment = pool.submit(fetch, urljoin(path, f'0/{self.VIDEO_START}.m4s'))
                self.assertEqual(init.result(timeout=3)[0], 200)
                status, body = segment.result(timeout=3)
                self.assertEqual((status, tfdt_of(body)), (200, 0))
                self.assertFalse(playlist.done())
            finally:
                release.set()
            self.assertEqual(playlist.result(timeout=3)[0], 200)

    def test_hls_segment_route_errors_and_cors_options(self):
        self.stream.live = False
        self.hls_manifest(self.VIDEO_START, self.AUDIO_START)
        v_path, _ = self.hls_playlist_with_path('video')
        sid = v_path.split('/')[2]

        opt = self.client.open(f'/hls/{sid}/video/0/init.mp4', method='OPTIONS')
        self.assertEqual(opt.status_code, 204)
        self.assertEqual(opt.headers.get('Access-Control-Allow-Origin'), '*')

        self.assertEqual(self.client.get(f'/hls/unknown/video/0/{self.VIDEO_START}.m4s').status_code, 404)
        self.assertEqual(self.client.get(f'/hls/{sid}/sub/0/{self.VIDEO_START}.m4s').status_code, 404)
        self.assertEqual(self.client.get(f'/hls/{sid}/video/9/init.mp4').status_code, 404)
        self.assertEqual(self.client.get(f'/hls/{sid}/video/9/{self.VIDEO_START}.m4s').status_code, 404)

        proxy.SEGMENT_SESSIONS[sid]['expires'] = self.now - 1
        self.assertEqual(self.client.get(f'/hls/{sid}/video/0/{self.VIDEO_START}.m4s').status_code, 410)


    def test_hls_playlists_gzip_negotiation_and_vary_header(self):
        self.stream.live = False
        self.hls_manifest(self.VIDEO_START, self.AUDIO_START)
        master_plain = self.client.get('/hls-master/1')
        self.assertEqual(master_plain.status_code, 200)
        self.assertNotIn('Content-Encoding', master_plain.headers)
        self.assertEqual(master_plain.headers.get('Vary'), 'Accept-Encoding')

        media_path = urlsplit(re.search(r'http://\S+/video/0\.m3u8', master_plain.data.decode())[0]).path
        media_plain = self.client.get(media_path)
        self.assertEqual(media_plain.status_code, 200)
        self.assertNotIn('Content-Encoding', media_plain.headers)
        self.assertEqual(media_plain.headers.get('Vary'), 'Accept-Encoding')

        for header in ('gzip', 'gzip, deflate, br', 'x-gzip', '*', 'deflate;q=0.5, gzip;q=0.8'):
            with self.subTest(accept_encoding=header):
                m_resp = self.client.get('/hls-master/1', headers={'Accept-Encoding': header})
                self.assertEqual(m_resp.headers.get('Content-Encoding'), 'gzip')
                self.assertEqual(m_resp.headers.get('Vary'), 'Accept-Encoding')
                self.assertEqual(gzip.decompress(m_resp.data), master_plain.data)

                v_resp = self.client.get(media_path, headers={'Accept-Encoding': header})
                self.assertEqual(v_resp.headers.get('Content-Encoding'), 'gzip')
                self.assertEqual(v_resp.headers.get('Vary'), 'Accept-Encoding')
                self.assertEqual(gzip.decompress(v_resp.data), media_plain.data)

        for header in ('', 'identity', 'br', 'gzip;q=0', 'gzip;q=0, *;q=1', 'x-gzip;q=0, *;q=1', 'gzip;q=bad'):
            with self.subTest(no_gzip=header):
                headers = {'Accept-Encoding': header} if header else {}
                resp = self.client.get(media_path, headers=headers)
                self.assertNotIn('Content-Encoding', resp.headers)
                self.assertEqual(resp.headers.get('Vary'), 'Accept-Encoding')
                self.assertEqual(resp.data, media_plain.data)

    def test_hls_large_event_playlist_compresses_and_invalidates_on_refresh(self):
        self.stream.live = False
        token = 'x' * 200
        def make_mpd(repeats, kind='dynamic'):
            return f"""<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="{kind}"><Period>
                <AdaptationSet contentType="video"><Representation id="v" bandwidth="3400000" codecs="hvc1">
                <SegmentTemplate timescale="10000000" initialization="hls/init_v.mp4" media="hls/v_$Time$.m4s?sig={token}">
                <SegmentTimeline><S t="{self.VIDEO_START}" d="40000000" r="{repeats}"/></SegmentTimeline></SegmentTemplate>
                </Representation></AdaptationSet>
                <AdaptationSet contentType="audio" lang="slk"><Representation id="a" bandwidth="128000" codecs="mp4a.40.2">
                <SegmentTemplate timescale="48000" initialization="hls/init_a.mp4" media="hls/a_$Time$.m4s?sig={token}">
                <SegmentTimeline><S t="{self.AUDIO_START}" d="192000" r="{repeats}"/></SegmentTimeline></SegmentTemplate>
                </Representation></AdaptationSet></Period></MPD>"""

        type(self).manifest = make_mpd(599, 'dynamic')
        master = self.client.get('/hls-master/1')
        media_path = urlsplit(re.search(r'http://\S+/video/0\.m3u8', master.data.decode())[0]).path

        with patch.object(proxy, '_render_hls_media', wraps=proxy._render_hls_media) as render_spy:
            plain = self.client.get(media_path)
            gz = self.client.get(media_path, headers={'Accept-Encoding': 'gzip'})
            gz_cached = self.client.get(media_path, headers={'Accept-Encoding': 'gzip'})
            self.assertEqual(render_spy.call_count, 1)

        self.assertEqual(gz.headers.get('Content-Encoding'), 'gzip')
        self.assertEqual(gz.data, gz_cached.data)
        self.assertEqual(gzip.decompress(gz.data), plain.data)
        self.assertLess(len(plain.data), 35000)
        self.assertGreater(len(plain.data) / len(gz.data), 5)
        self.assertNotIn(b'/segproxy/', plain.data)
        self.assertNotIn(b'#EXT-X-ENDLIST', plain.data)
        self.assertEqual(plain.data.decode().count('#EXTINF:'), 600)

        type(self).manifest = make_mpd(600, 'static')
        self.now += proxy.HLS_REFRESH_SECONDS
        plain_after = self.client.get(media_path)
        gz_after = self.client.get(media_path, headers={'Accept-Encoding': 'gzip'})
        self.assertIn(b'#EXT-X-ENDLIST', plain_after.data)
        self.assertEqual(plain_after.data.decode().count('#EXTINF:'), 601)
        self.assertEqual(gzip.decompress(gz_after.data), plain_after.data)

class HlsChasePlayTests(unittest.TestCase):
    def test_hls_event_chase_play_and_tfdt_rebase(self):
        import struct
        import dash_proxy
        mpd = b"""<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
  <BaseURL>https://cdn.example.com/live/</BaseURL>
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v1" bandwidth="3400000" codecs="hvc1.1.6.L120.b0" width="1280" height="720">
        <SegmentTemplate timescale="10000000" initialization="init_v.mp4" media="seg_v_$Time$.m4s">
          <SegmentTimeline>
            <S t="17951271000000000" d="100000000" r="2"/>
          </SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="slk">
      <Representation id="a1" bandwidth="128000" codecs="mp4a.40.2">
        <SegmentTemplate timescale="48000" initialization="init_a.mp4" media="seg_a_$Time$.m4s">
          <SegmentTimeline>
            <S t="86166100800000" d="480000" r="2"/>
          </SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
        origins = []
        tracks, is_dynamic, t0 = dash_proxy._parse_hls_tracks(mpd, 'https://cdn.example.com/index.mpd', 'http://local:5050/segproxy/sid1/', origins)
        self.assertTrue(is_dynamic)
        self.assertEqual(t0, 1795127100.0)
        self.assertEqual(len(tracks['video']), 1)
        self.assertEqual(len(tracks['audio']), 1)
        self.assertEqual(len(tracks['video'][0]['segments']), 3)
        self.assertEqual(tracks['video'][0]['init'], '0/init.mp4')
        self.assertEqual(tracks['video'][0]['segments'][0][1], '0/17951271000000000.m4s')

        master = dash_proxy._render_hls_master(tracks, 'http://local:5050', 'sid1').decode()
        self.assertIn('#EXT-X-VERSION:7', master)
        self.assertIn('LANGUAGE="slk",DEFAULT=YES', master)
        self.assertIn('CODECS="hvc1.1.6.L120.b0,mp4a.40.2"', master)

        media_live = dash_proxy._render_hls_media(tracks['video'][0], True, True).decode()
        self.assertIn('#EXT-X-PLAYLIST-TYPE:EVENT', media_live)
        self.assertIn('#EXT-X-START:TIME-OFFSET=0.0', media_live)
        self.assertNotIn('#EXT-X-ENDLIST', media_live)

        media_ended = dash_proxy._render_hls_media(tracks['video'][0], False, True).decode()
        self.assertIn('#EXT-X-PLAYLIST-TYPE:EVENT', media_ended)
        self.assertIn('#EXT-X-ENDLIST', media_ended)

        # Verify _rebase_moof_tfdt rewrites 64-bit tfdt v1 accurately
        tfdt_payload = struct.pack('>B3sQ', 1, b'\x00\x00\x00', 17951271000000000 + 80000000)
        tfdt_box = struct.pack('>I4s', 8 + len(tfdt_payload), b'tfdt') + tfdt_payload
        traf_box = struct.pack('>I4s', 8 + len(tfdt_box), b'traf') + tfdt_box
        moof_box = struct.pack('>I4s', 8 + len(traf_box), b'moof') + traf_box
        rebased = dash_proxy._rebase_moof_tfdt(moof_box, 1795127100.0, 10000000)
        new_bmdt = struct.unpack('>Q', rebased[28:36])[0]
        self.assertEqual(new_bmdt, 80000000)


class StitchedHlsTests(unittest.TestCase):
    def _make_mpd(self, start_t, count, dur=10, timescale=1):
        lines = [
            '<?xml version="1.0"?>',
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">',
            '  <Period>',
            '    <AdaptationSet contentType="video" mimeType="video/mp4">',
            '      <Representation id="v1" bandwidth="2000000" width="1280" height="720" codecs="avc1.4d401f">',
            f'        <SegmentTemplate timescale="{timescale}" initialization="init.mp4" media="$Time$.m4s">',
            f'          <SegmentTimeline><S t="{start_t}" d="{dur}" r="{count - 1}"/></SegmentTimeline>',
            '        </SegmentTemplate>',
            '      </Representation>',
            '    </AdaptationSet>',
            '  </Period>',
            '</MPD>',
        ]
        return '\n'.join(lines).encode('utf-8')

    def test_stitched_hls_renders_discontinuity_start_offset_and_serves_parts(self):
        from types import SimpleNamespace
        from flask import Flask
        import dash_proxy as dp

        app = Flask(__name__)
        app.register_blueprint(dp.dash_proxy)
        client = app.test_client()

        mpds = {
            'http://cdn.test/prev/manifest.mpd': self._make_mpd(1000, 6, dur=10),   # 60s -> tail 20s = 2 segs
            'http://cdn.test/main/manifest.mpd': self._make_mpd(2000, 4, dur=10),   # 40s
            'http://cdn.test/next/manifest.mpd': self._make_mpd(3000, 6, dur=10),   # 60s -> head 15s = 2 segs
        }

        class FakeResp:
            def __init__(self, url, content, status_code=200):
                self.url = url
                self.content = content
                self.status_code = status_code
                self.headers = {'Content-Type': 'application/octet-stream'}
            def raise_for_status(self):
                if self.status_code >= 400:
                    raise dp.requests.HTTPError(f'{self.status_code}')
            def iter_content(self, chunk_size=65536):
                yield self.content
            def close(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        class FakeSession:
            def __init__(self):
                self.cookies = dp.requests.cookies.RequestsCookieJar()
            def get(self, url, **kwargs):
                if url in mpds:
                    return FakeResp(url, mpds[url])
                if url.endswith('init.mp4'):
                    return FakeResp(url, b'INIT-' + url.encode())
                if url.endswith('.m4s'):
                    return FakeResp(url, b'SEG-' + url.encode())
                return FakeResp(url, b'', 404)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        def make_info(name):
            return SimpleNamespace(url=f'http://cdn.test/{name}/manifest.mpd', manifest_type='mpd', user_agent='UA', live=False)

        with patch.object(dp, '_CDNSession', FakeSession):
            with app.test_request_context('/movie/u/p/1.m3u8'):
                master_resp = dp.proxy_hls_stitched_master([
                    ('prev', lambda: make_info('prev'), 'tail', 20),
                    ('main', lambda: make_info('main'), 'full', 0),
                    ('next', lambda: make_info('next'), 'head', 15),
                ], 'http://proxy.test', 'test-stitch-1')
            self.assertEqual(master_resp.status_code, 200)
            master_txt = master_resp.get_data(as_text=True)
            self.assertIn('/hls/', master_txt)
            sid = master_txt.split('/hls/')[1].split('/')[0]

            media = client.get(f'/hls/{sid}/video/0.m3u8')
            self.assertEqual(media.status_code, 200)
            mtxt = media.get_data(as_text=True)
            self.assertIn('#EXT-X-PLAYLIST-TYPE:VOD', mtxt)
            self.assertIn('#EXT-X-START:TIME-OFFSET=20.000,PRECISE=YES', mtxt)
            self.assertEqual(mtxt.count('#EXT-X-DISCONTINUITY'), 2)
            self.assertIn('p0/0/init.mp4', mtxt)
            self.assertIn('p1/0/init.mp4', mtxt)
            self.assertIn('p2/0/init.mp4', mtxt)
            self.assertIn('p0/0/1040.m4s', mtxt)
            self.assertIn('p1/0/2000.m4s', mtxt)
            self.assertIn('p2/0/3000.m4s', mtxt)

            seg = client.get(f'/hls/{sid}/video/p1/0/2000.m4s')
            self.assertEqual(seg.status_code, 200)
            self.assertEqual(seg.data, b'SEG-http://cdn.test/main/2000.m4s')

            # Failed prev/next parts must be skipped silently without breaking main
            with app.test_request_context('/movie/u/p/2.m3u8'):
                def broken():
                    raise dp.requests.ConnectionError('boom')
                master2 = dp.proxy_hls_stitched_master([
                    ('prev', broken, 'tail', 20),
                    ('main', lambda: make_info('main'), 'full', 0),
                    ('next', broken, 'head', 15),
                ], 'http://proxy.test', 'test-stitch-2')
            sid2 = master2.get_data(as_text=True).split('/hls/')[1].split('/')[0]
            mtxt2 = client.get(f'/hls/{sid2}/video/0.m3u8').get_data(as_text=True)
            self.assertNotIn('#EXT-X-DISCONTINUITY', mtxt2)
            self.assertNotIn('#EXT-X-START:', mtxt2)
            self.assertIn('p0/0/2000.m4s', mtxt2)

            with app.test_request_context('/movie/u/p/2.m3u8?quality=best'):
                best_stitch = dp.proxy_hls_stitched_master([
                    ('main', lambda: make_info('main'), 'full', 0),
                ], 'http://proxy.test', 'test-stitch-2')
            self.assertEqual(best_stitch.get_data(as_text=True).count('#EXT-X-STREAM-INF:'), 1)

            with app.test_request_context('/movie/u/p/2.m3u8?quality=bad'):
                bad_stitch = dp.proxy_hls_stitched_master([
                    ('main', lambda: make_info('main'), 'full', 0),
                ], 'http://proxy.test', 'test-stitch-2')
            self.assertEqual(bad_stitch[1], 400)
            self.assertEqual(bad_stitch[0], {'error': 'invalid_quality', 'supported': ['all', 'best']})

    def _stitch(self, languages, prev_error=None):
        """Stitch prev/main/next with the given audio languages; returns (load order, playlists)."""
        from types import SimpleNamespace
        from flask import Flask
        import dash_proxy as dp

        def mpd(start, langs):
            template = (f'<SegmentTemplate timescale="1" initialization="i.mp4" media="$Time$.m4s"><SegmentTimeline>'
                        f'<S t="{start}" d="10" r="5"/></SegmentTimeline></SegmentTemplate>')
            video = ('<AdaptationSet contentType="video"><Representation id="v" bandwidth="1" codecs="avc1.4d401f">'
                     f'{template}</Representation></AdaptationSet>')
            audio = ''.join(f'<AdaptationSet contentType="audio" lang="{lang}"><Representation id="{lang}" bandwidth="1" '
                            f'codecs="mp4a.40.2">{template}</Representation></AdaptationSet>' for lang in langs)
            return (f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"><Period>{video}{audio}</Period></MPD>').encode()

        order = []

        def load(name):
            order.append(name)
            if name == 'prev' and prev_error is not None:
                raise prev_error
            return SimpleNamespace(url=f'http://cdn.test/{name}/m.mpd', manifest_type='mpd', user_agent='UA', live=False)

        def get(session, url, **kwargs):
            name = url.split('/')[3]
            response = MagicMock(url=url, content=mpd(1000, languages[name]))
            response.__enter__.return_value = response
            return response

        app = Flask(__name__)
        app.register_blueprint(dp.dash_proxy)
        with patch.object(dp._CDNSession, 'get', get), app.test_request_context('/movie/u/p/1.m3u8'):
            master = dp.proxy_hls_stitched_master([
                ('prev', lambda: load('prev'), 'tail', 20),
                ('main', lambda: load('main'), 'full', 0),
                ('next', lambda: load('next'), 'head', 20),
            ], 'http://proxy.test')
            sid = master.get_data(as_text=True).split('/hls/')[1].split('/')[0]
            client = app.test_client()
            return order, {
                (kind, idx): client.get(f'/hls/{sid}/{kind}/{idx}.m3u8').get_data(as_text=True)
                for kind, count in (('video', 1), ('audio', len(languages['main']))) for idx in range(count)
            }

    def _recording_with_broken_addresses(self, broken, live=False):
        """Play a recording whose first ``broken`` addresses answer 404; yields (path, status, addresses asked)."""
        from types import SimpleNamespace
        from flask import Flask
        import dash_proxy as dp

        app = Flask(__name__)
        app.register_blueprint(dp.dash_proxy)
        asked = []

        def info():
            asked.append(1)
            return SimpleNamespace(url=f'http://cdn.test/{len(asked)}/m.mpd', manifest_type='mpd', user_agent='UA', live=live)

        def get(session, url, **kwargs):
            response = dp.requests.Response()
            response.url, response._content, response.raw = url, self._make_mpd(1000, 6), MagicMock()
            response.status_code = 404 if int(url.split('/')[3]) <= broken else 200
            return response

        app.add_url_rule('/dash', 'd', lambda: dp.proxy_manifest(info, 'http://proxy.test'))
        app.add_url_rule('/hls', 'h', lambda: dp.proxy_hls_master(info, 'http://proxy.test'))
        app.add_url_rule('/stitched', 's', lambda: dp.proxy_hls_stitched_master([('main', info, 'full', 0)], 'http://proxy.test'))
        with patch.object(dp._CDNSession, 'get', get):
            for path in ('/dash', '/hls', '/stitched'):
                asked.clear()
                yield path, app.test_client().get(path).status_code, len(asked)

    def test_recording_asks_for_another_address_after_404(self):
        self.assertEqual(list(self._recording_with_broken_addresses(2)),
                         [('/dash', 200, 3), ('/hls', 200, 3), ('/stitched', 200, 3)])

    def test_recording_gives_up_when_every_address_is_broken(self):
        self.assertEqual(list(self._recording_with_broken_addresses(99)),
                         [('/dash', 502, 4), ('/hls', 502, 4), ('/stitched', 502, 4)])

    def test_live_404_does_not_spend_more_api_requests(self):
        self.assertEqual(list(self._recording_with_broken_addresses(99, live=True))[:2],
                         [('/dash', 502, 1), ('/hls', 502, 1)])

    def test_stitched_hls_skips_neighbours_magio_refuses(self):
        from client import NetConnectionError
        from magiogo import ApiCooldownError, MagioGoException

        languages = {'prev': ['slk'], 'main': ['slk'], 'next': ['slk']}
        for error in (NetConnectionError('x'), ApiCooldownError(60), MagioGoException('X', 'x')):
            with self.subTest(error=type(error).__name__):
                order, playlists = self._stitch(languages, error)
                self.assertEqual(order, ['main', 'next', 'prev'])
                video = playlists['video', 0]
                self.assertEqual(video.count('#EXTINF'), 8)
                self.assertEqual(video.count('#EXT-X-DISCONTINUITY'), 1)
                self.assertNotIn('#EXT-X-START:', video)

    def _stitch_chain(self, refused=(), without_subtitles=()):
        """Stitch far/near + main + n1/n2; returns (load order, {kind: names of the parts played})."""
        from types import SimpleNamespace
        from flask import Flask
        import dash_proxy as dp

        starts = {'far': 1000, 'near': 2000, 'main': 3000, 'n1': 4000, 'n2': 5000}
        order = []

        def factory(name):
            def load():
                order.append(name)
                if name in refused:
                    raise RuntimeError('refused')
                return SimpleNamespace(url=f'http://cdn.test/{name}/m.mpd', manifest_type='mpd', user_agent='UA', live=False)
            return load

        def get(session, url, **kwargs):
            name = url.split('/')[3]
            content = self._make_mpd(starts[name], 6)
            if name not in without_subtitles:
                subtitles = content[content.index(b'<AdaptationSet'):content.index(b'</Period>')].replace(b'video', b'text')
                content = content.replace(b'</Period>', subtitles + b'</Period>')
            response = MagicMock(url=url, content=content)
            response.__enter__.return_value = response
            return response

        app = Flask(__name__)
        app.register_blueprint(dp.dash_proxy)
        with patch.object(dp._CDNSession, 'get', get), app.test_request_context('/movie/u/p/1.m3u8'):
            master = dp.proxy_hls_stitched_master([
                ('prev', factory('far'), 'tail', 20), ('prev', factory('near'), 'full', 0),
                ('main', factory('main'), 'full', 0),
                ('next', factory('n1'), 'full', 0), ('next', factory('n2'), 'head', 20),
            ], 'http://proxy.test')
        tracks = dp.HLS_CACHE[master.get_data(as_text=True).split('/hls/')[1].split('/')[0]]['tracks']
        names = {start // 1000: name for name, start in starts.items()}
        return order, {kind: [names[part['segments'][0][2] // 1000] for part in tracks[kind][0]['parts']]
                       for kind in ('video', 'subtitles') if tracks[kind]}

    def test_stitched_hls_loads_the_chain_outwards_from_the_movie(self):
        order, played = self._stitch_chain()
        self.assertEqual(order, ['main', 'n1', 'n2', 'near', 'far'])
        self.assertEqual(played, dict.fromkeys(('video', 'subtitles'), ['far', 'near', 'main', 'n1', 'n2']))

    def test_stitched_hls_leaves_no_hole_when_a_nearer_programme_is_refused(self):
        order, played = self._stitch_chain(refused=('n1', 'near'))
        self.assertEqual(order, ['main', 'n1', 'near'])
        self.assertEqual(played['video'], ['main'])
        self.assertEqual(self._stitch_chain(refused=('n2', 'far'))[1]['video'], ['near', 'main', 'n1'])

    def test_stitched_hls_ends_subtitles_where_a_following_programme_lacks_them(self):
        _, played = self._stitch_chain(without_subtitles=('n1',))
        self.assertEqual(played['video'], ['far', 'near', 'main', 'n1', 'n2'])
        self.assertEqual(played['subtitles'], ['far', 'near', 'main'])

    def test_stitched_hls_keeps_every_audio_track_as_long_as_the_video(self):
        for prev in (['slk'], []):
            with self.subTest(prev=prev):
                _, playlists = self._stitch({'prev': prev, 'main': ['slk', 'eng'], 'next': ['slk']})
                shapes = {(p.count('#EXTINF'), p.count('#EXT-X-DISCONTINUITY')) for p in playlists.values()}
                self.assertEqual(shapes, {(10, 2) if prev else (8, 1)})


    def test_stitched_hls_includes_subtitles_when_prev_has_them_and_skips_if_prev_missing(self):
        from types import SimpleNamespace
        from flask import Flask
        import dash_proxy as dp

        def make_mpd(start_t, count, with_sub=True):
            sub = ''
            if with_sub:
                sub = (
                    '    <AdaptationSet contentType="text" mimeType="application/mp4" lang="slo">'
                    '      <Representation id="s1" bandwidth="100" codecs="stpp">'
                    '        <SegmentTemplate timescale="10000000" initialization="sub-init.mp4" media="sub-$Time$.m4s">'
                    f'          <SegmentTimeline><S t="{start_t}" d="100000000" r="{count - 1}"/></SegmentTimeline>'
                    '        </SegmentTemplate>'
                    '      </Representation>'
                    '    </AdaptationSet>'
                )
            return (
                '<?xml version="1.0"?>'
                '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"><Period>'
                '  <AdaptationSet contentType="video" mimeType="video/mp4">'
                '    <Representation id="v1" bandwidth="2000000" width="1280" height="720" codecs="avc1.4d401f">'
                '      <SegmentTemplate timescale="10000000" initialization="init.mp4" media="$Time$.m4s">'
                f'        <SegmentTimeline><S t="{start_t}" d="100000000" r="{count - 1}"/></SegmentTimeline>'
                '      </SegmentTemplate>'
                '    </Representation>'
                '  </AdaptationSet>'
                + sub +
                '</Period></MPD>'
            ).encode('utf-8')

        class FakeResp:
            def __init__(self, url, content):
                self.url = url
                self.content = content
                self.status_code = 200
                self.headers = {'Content-Type': 'video/mp4'}
            def raise_for_status(self):
                pass
            def iter_content(self, chunk_size=65536):
                yield self.content
            def close(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        def run_case(channel_key, prev_sub):
            app = Flask(__name__)
            app.register_blueprint(dp.dash_proxy)
            client = app.test_client()
            dp.SEGMENT_CACHE.clear()
            mpds = {
                'http://cdn.test/sub-prev/manifest.mpd': make_mpd(17000000000000000, 3, prev_sub),
                'http://cdn.test/sub-main/manifest.mpd': make_mpd(17000000300000000, 4, True),
                'http://cdn.test/sub-next/manifest.mpd': make_mpd(17000000700000000, 3, True),
            }

            class FakeSession:
                def __init__(self):
                    self.cookies = dp.requests.cookies.RequestsCookieJar()
                def get(self, url, **kwargs):
                    if url in mpds:
                        return FakeResp(url, mpds[url])
                    if url.endswith('sub-init.mp4'):
                        return FakeResp(url, b'ftyp-sub')
                    if 'sub-' in url and url.endswith('.m4s'):
                        return FakeResp(url, moof(17000000320000000) + b'mdat-sub')
                    return FakeResp(url, b'INIT')
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    pass

            def info(name):
                return SimpleNamespace(url=f'http://cdn.test/{name}/manifest.mpd', manifest_type='mpd', user_agent='UA', live=False)

            with patch.object(dp, '_CDNSession', FakeSession):
                with app.test_request_context('/movie/u/p/sub.m3u8'):
                    master = dp.proxy_hls_stitched_master([
                        ('prev', lambda: info('sub-prev'), 'tail', 20),
                        ('main', lambda: info('sub-main'), 'full', 0),
                        ('next', lambda: info('sub-next'), 'head', 15),
                    ], 'http://proxy.test', channel_key)
                mtxt = master.get_data(as_text=True)
                sid = mtxt.split('/hls/')[1].split('/')[0]
                sub_pl = client.get(f'/hls/{sid}/subtitles/0.m3u8') if prev_sub else None
                seg = client.get(f'/hls/{sid}/subtitles/p1/0/17000000300000000.m4s') if prev_sub else None
                return mtxt, sub_pl, seg

        # Case 1: all parts have subtitles -> stitched & tfdt rebased
        mtxt1, sub_pl, seg = run_case('test-stitch-sub-ok', True)
        self.assertIn('TYPE=SUBTITLES', mtxt1)
        self.assertIn('SUBTITLES="subs"', mtxt1)
        self.assertEqual(sub_pl.status_code, 200)
        stxt = sub_pl.get_data(as_text=True)
        self.assertIn('p0/0/', stxt)
        self.assertIn('p1/0/', stxt)
        self.assertIn('p2/0/', stxt)
        self.assertEqual(stxt.count('#EXT-X-DISCONTINUITY'), 2)
        self.assertIn('#EXT-X-MAP:URI="p1/0/init.mp4"', stxt)
        self.assertEqual(seg.status_code, 200)
        self.assertEqual(tfdt_of(seg.data), 20000000)

        # Case 2: prev lacks subtitles -> omitted to prevent start_offset shift
        mtxt2, _, _ = run_case('test-stitch-sub-no-prev', False)
        self.assertNotIn('TYPE=SUBTITLES', mtxt2)
        self.assertNotIn('SUBTITLES="subs"', mtxt2)


class HlsImprovementsTests(unittest.TestCase):
    def _app_client(self):
        from flask import Flask
        import dash_proxy as dp
        app = Flask(__name__)
        app.register_blueprint(dp.dash_proxy)
        dp.SEGMENT_CACHE.clear()
        return app, app.test_client(), dp

    def test_cdn_segment_retries_once_on_transient_error(self):
        app, client, dp = self._app_client()
        calls = []

        class OkResp:
            status_code = 200
            headers = {'Content-Type': 'video/mp4'}
            content = b'OK-DATA'
            def iter_content(self, chunk_size=65536):
                yield b'OK-DATA'
            def close(self):
                pass

        class FailThenOkSession:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def get(self, url, **kwargs):
                calls.append(url)
                if len(calls) == 1:
                    raise dp.requests.ConnectionError('reset')
                return OkResp()

        sess = {'user_agent': 'UA', 'cookies': dp.requests.cookies.RequestsCookieJar(), 'origins': []}
        with patch.object(dp, '_CDNSession', FailThenOkSession), patch.object(dp.time, 'sleep'):
            with app.test_request_context('/segproxy/s1/0/seg.m4s'):
                resp = dp._proxy_upstream_segment('s1', sess, 'http://cdn.test/retry.m4s')
                body = b''.join(resp.response)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body, b'OK-DATA')
        self.assertEqual(len(calls), 2)

        # Also verify HTTP 503 retries once
        calls.clear()
        class Bad503Resp:
            status_code = 503
            headers = {}
            def close(self):
                pass
        class S503ThenOkSession:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def get(self, url, **kwargs):
                calls.append(url)
                return Bad503Resp() if len(calls) == 1 else OkResp()

        dp.SEGMENT_CACHE.clear()
        with patch.object(dp, '_CDNSession', S503ThenOkSession), patch.object(dp.time, 'sleep'):
            with app.test_request_context('/segproxy/s1/0/seg2.m4s'):
                resp = dp._proxy_upstream_segment('s1', sess, 'http://cdn.test/retry503.m4s')
                body = b''.join(resp.response)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body, b'OK-DATA')
        self.assertEqual(len(calls), 2)

    def test_hls_master_exposes_all_video_renditions_for_abr(self):
        from types import SimpleNamespace
        app, client, dp = self._app_client()
        mpd = b"""<?xml version="1.0"?>
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4">
              <Representation id="vlow" bandwidth="1200000" width="960" height="540" codecs="avc1.4d401f">
                <SegmentTemplate timescale="1" initialization="$RepresentationID$-init.mp4" media="$RepresentationID$-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
              <Representation id="vhigh" bandwidth="5000000" width="1920" height="1080" codecs="avc1.640028">
                <SegmentTemplate timescale="1" initialization="$RepresentationID$-init.mp4" media="$RepresentationID$-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
              <Representation id="vmid" bandwidth="2800000" width="1280" height="720" codecs="avc1.4d401f">
                <SegmentTemplate timescale="1" initialization="$RepresentationID$-init.mp4" media="$RepresentationID$-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>"""

        class FakeResp:
            url = 'http://cdn.test/abr/manifest.mpd'
            content = mpd
            def raise_for_status(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        class FakeSession:
            def __init__(self):
                self.cookies = dp.requests.cookies.RequestsCookieJar()
            def get(self, url, **kwargs):
                return FakeResp()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        info = SimpleNamespace(url='http://cdn.test/abr/manifest.mpd', manifest_type='mpd', user_agent='UA', live=False)
        with patch.object(dp, '_CDNSession', FakeSession):
            with app.test_request_context('/movie/u/p/1.m3u8'):
                master = dp.proxy_hls_master(info, 'http://proxy.test', 'abr-chan-1')
        mtxt = master.get_data(as_text=True)
        self.assertEqual(mtxt.count('#EXT-X-STREAM-INF:'), 3)
        self.assertLess(mtxt.index('BANDWIDTH=5000000'), mtxt.index('BANDWIDTH=2800000'))
        self.assertLess(mtxt.index('BANDWIDTH=2800000'), mtxt.index('BANDWIDTH=1200000'))
        sid = mtxt.split('/hls/')[1].split('/')[0]
        self.assertEqual(client.get(f'/hls/{sid}/video/0.m3u8').status_code, 200)
        self.assertEqual(client.get(f'/hls/{sid}/video/1.m3u8').status_code, 200)
        self.assertEqual(client.get(f'/hls/{sid}/video/2.m3u8').status_code, 200)

    def test_segment_lru_cache_serves_hits_and_evicts_lru(self):
        app, client, dp = self._app_client()
        calls = []

        class OkResp:
            status_code = 200
            headers = {'Content-Type': 'video/mp4'}
            def __init__(self, payload):
                self.content = payload
            def iter_content(self, chunk_size=65536):
                yield self.content
            def close(self):
                pass

        class CountingSession:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def get(self, url, **kwargs):
                calls.append((url, kwargs.get('headers', {}).get('Range')))
                return OkResp(b'SEG:' + url.encode())

        sess = {'user_agent': 'UA', 'cookies': dp.requests.cookies.RequestsCookieJar(), 'origins': []}
        with patch.object(dp, '_CDNSession', CountingSession):
            with app.test_request_context('/segproxy/s1/0/a.m4s'):
                r1 = b''.join(dp._proxy_upstream_segment('s1', sess, 'http://cdn.test/a.m4s').response)
            with app.test_request_context('/segproxy/s1/0/a.m4s'):
                r2 = b''.join(dp._proxy_upstream_segment('s1', sess, 'http://cdn.test/a.m4s').response)
            # Range request must bypass cache
            with app.test_request_context('/segproxy/s1/0/a.m4s', headers={'Range': 'bytes=0-3'}):
                b''.join(dp._proxy_upstream_segment('s1', sess, 'http://cdn.test/a.m4s').response)

        self.assertEqual(r1, r2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], None)
        self.assertEqual(calls[1][1], 'bytes=0-3')

        # Test LRU eviction
        tiny = dp._SegmentCache(max_mb=1)
        tiny.max_bytes = 10
        tiny.put('k1', b'12345', {}, 60)
        tiny.put('k2', b'67890', {}, 60)
        # Touch k1 so k2 becomes LRU
        self.assertIsNotNone(tiny.get('k1'))
        tiny.put('k3', b'abcde', {}, 60)
        self.assertIsNotNone(tiny.get('k1'))
        self.assertIsNone(tiny.get('k2'))
        self.assertIsNotNone(tiny.get('k3'))

    def test_hls_subtitles_adaptation_set_exported_in_master_and_media(self):
        from types import SimpleNamespace
        app, client, dp = self._app_client()
        mpd = b"""<?xml version="1.0"?>
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4">
              <Representation id="v1" bandwidth="2000000" width="1280" height="720" codecs="avc1.4d401f">
                <SegmentTemplate timescale="1" initialization="v-init.mp4" media="v-$Time$.m4s">
                  <SegmentTimeline><S t="100000" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="text" mimeType="text/vtt" lang="slk">
              <Representation id="sub1" bandwidth="1000">
                <SegmentTemplate timescale="1" media="sub-$Time$.vtt">
                  <SegmentTimeline><S t="100000" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>"""

        class FakeResp:
            def __init__(self, url, content):
                self.url = url
                self.content = content
                self.status_code = 200
                self.headers = {'Content-Type': 'text/vtt'}
            def raise_for_status(self):
                pass
            def iter_content(self, chunk_size=65536):
                yield self.content
            def close(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        class FakeSession:
            def __init__(self):
                self.cookies = dp.requests.cookies.RequestsCookieJar()
            def get(self, url, **kwargs):
                if url.endswith('manifest.mpd'):
                    return FakeResp(url, mpd)
                if url.endswith('.vtt'):
                    return FakeResp(url, b'WEBVTT\n\n00:00.000 --> 00:02.000\nAhoj\n')
                return FakeResp(url, b'INIT')
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        info = SimpleNamespace(url='http://cdn.test/sub/manifest.mpd', manifest_type='mpd', user_agent='UA', live=False)
        with patch.object(dp, '_CDNSession', FakeSession):
            with app.test_request_context('/movie/u/p/1.m3u8'):
                master = dp.proxy_hls_master(info, 'http://proxy.test', 'sub-chan-1')
            mtxt = master.get_data(as_text=True)
            self.assertIn('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Slovak",LANGUAGE="slk"', mtxt)
            self.assertIn('SUBTITLES="subs"', mtxt)
            sid = mtxt.split('/hls/')[1].split('/')[0]

            sub_pl = client.get(f'/hls/{sid}/subtitles/0.m3u8')
            self.assertEqual(sub_pl.status_code, 200)
            stxt = sub_pl.get_data(as_text=True)
            self.assertNotIn('#EXT-X-MAP', stxt)
            self.assertIn('0/100000.m4s', stxt)

            # init.mp4 for init-less WebVTT track must return 404
            self.assertEqual(client.get(f'/hls/{sid}/subtitles/0/init.mp4').status_code, 404)

            seg = client.get(f'/hls/{sid}/subtitles/0/100000.m4s')
            self.assertEqual(seg.status_code, 200)
            self.assertIn(b'WEBVTT', seg.data)

    def test_hls_fmp4_subtitles_rebase_tfdt(self):
        from types import SimpleNamespace
        app, client, dp = self._app_client()
        mpd = b"""<?xml version="1.0"?>
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4">
              <Representation id="v1" bandwidth="2000000" width="1280" height="720" codecs="avc1.4d401f">
                <SegmentTemplate timescale="10000000" initialization="v-init.mp4" media="v-$Time$.m4s">
                  <SegmentTimeline><S t="17000000000000000" d="40000000" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="text" mimeType="application/mp4" lang="slo">
              <Representation id="sub1" bandwidth="1000" codecs="stpp">
                <SegmentTemplate timescale="10000000" initialization="sub-init.mp4" media="sub-$Time$.m4s">
                  <SegmentTimeline><S t="17000000000000000" d="40000000" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>"""

        class FakeResp:
            def __init__(self, url, content, content_type='video/mp4'):
                self.url = url
                self.content = content
                self.status_code = 200
                self.headers = {'Content-Type': content_type}
            def raise_for_status(self):
                pass
            def iter_content(self, chunk_size=65536):
                # Small chunks, so that cue times are split between them.
                for i in range(0, len(self.content), 7):
                    yield self.content[i:i + 7]
            def close(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        # 472222:13:20 is the 1700000000 s at which the timeline starts.
        ttml = (b'<body begin="00:00:00.000"><p begin="472222:13:22.099" end="472222:13:24.408"/>'
                b'<p begin="472222:13:19.900" end="472222:13:21"/></body>')

        class FakeSession:
            def __init__(self):
                self.cookies = dp.requests.cookies.RequestsCookieJar()
            def get(self, url, **kwargs):
                if url.endswith('manifest.mpd'):
                    return FakeResp(url, mpd, 'application/dash+xml')
                if url.endswith('sub-init.mp4'):
                    return FakeResp(url, b'ftyp-sub-init')
                if 'sub-' in url and url.endswith('.m4s'):
                    return FakeResp(url, moof(17000000020000000) + ttml)
                return FakeResp(url, b'INIT')
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        info = SimpleNamespace(url='http://cdn.test/fmp4sub/manifest.mpd', manifest_type='mpd', user_agent='UA', live=False)
        with patch.object(dp, '_CDNSession', FakeSession):
            with app.test_request_context('/movie/u/p/1.m3u8'):
                master = dp.proxy_hls_master(info, 'http://proxy.test', 'fmp4sub-chan-1')
            mtxt = master.get_data(as_text=True)
            self.assertIn('TYPE=SUBTITLES', mtxt)
            self.assertIn('SUBTITLES="subs"', mtxt)
            sid = mtxt.split('/hls/')[1].split('/')[0]

            sub_pl = client.get(f'/hls/{sid}/subtitles/0.m3u8')
            self.assertEqual(sub_pl.status_code, 200)
            stxt = sub_pl.get_data(as_text=True)
            self.assertIn('#EXT-X-MAP:URI="0/init.mp4"', stxt)

            init_resp = client.get(f'/hls/{sid}/subtitles/0/init.mp4')
            self.assertEqual(init_resp.status_code, 200)
            # An unread stream keeps its request context, which then breaks whichever test it is collected in.
            self.assertEqual(init_resp.data, b'ftyp-sub-init')

            seg = client.get(f'/hls/{sid}/subtitles/0/17000000000000000.m4s')
            self.assertEqual(seg.status_code, 200)
            self.assertEqual(tfdt_of(seg.data), 20000000)
            # Players time TTML cues by the text itself, so it has to move together with tfdt.
            self.assertEqual(
                seg.data[-len(ttml):],
                b'<body begin="00:00:00.000"><p begin="000000:00:02.099" end="000000:00:04.408"/>'
                b'<p begin="000000:00:00.000" end="000000:00:01"/></body>')
            self.assertEqual(len(seg.data), len(moof(0) + ttml))

    def test_hls_quality_selection_matches_dash_and_reuses_session(self):
        from types import SimpleNamespace
        app, _, dp = self._app_client()
        mpd = b"""<?xml version="1.0"?>
        <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
          <Period>
            <AdaptationSet contentType="video" mimeType="video/mp4">
              <Representation id="v540" bandwidth="1800000" width="960" height="540" codecs="avc1.4d401f">
                <SegmentTemplate timescale="1" initialization="$RepresentationID$-init.mp4" media="$RepresentationID$-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
              <Representation id="v720low" bandwidth="1500000" width="1280" height="720" codecs="avc1.4d401f">
                <SegmentTemplate timescale="1" initialization="$RepresentationID$-init.mp4" media="$RepresentationID$-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
              <Representation id="v720high" bandwidth="3400000" width="1280" height="720" codecs="avc1.640028">
                <SegmentTemplate timescale="1" initialization="$RepresentationID$-init.mp4" media="$RepresentationID$-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="slo">
              <Representation id="a1" bandwidth="128000" codecs="mp4a.40.2">
                <SegmentTemplate timescale="1" initialization="a1-init.mp4" media="a1-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="eng">
              <Representation id="a2" bandwidth="128000" codecs="mp4a.40.2">
                <SegmentTemplate timescale="1" initialization="a2-init.mp4" media="a2-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
            <AdaptationSet contentType="text" mimeType="application/mp4" lang="slo">
              <Representation id="s1" bandwidth="1000" codecs="stpp">
                <SegmentTemplate timescale="1" initialization="s1-init.mp4" media="s1-$Time$.m4s">
                  <SegmentTimeline><S t="0" d="4" r="1"/></SegmentTimeline>
                </SegmentTemplate>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>"""

        fetch_count = 0
        info_count = 0

        def stream_factory():
            nonlocal info_count
            info_count += 1
            return SimpleNamespace(url='http://cdn.test/q/manifest.mpd', manifest_type='mpd', user_agent='UA', live=False)

        class FakeResp:
            url = 'http://cdn.test/q/manifest.mpd'
            content = mpd
            def raise_for_status(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        class FakeSession:
            def __init__(self):
                self.cookies = dp.requests.cookies.RequestsCookieJar()
            def get(self, url, **kwargs):
                nonlocal fetch_count
                fetch_count += 1
                return FakeResp()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        with patch.object(dp, '_CDNSession', FakeSession):
            with app.test_request_context('/live/u/p/1.m3u8?quality=unknown'):
                bad = dp.proxy_hls_master(stream_factory, 'http://proxy.test', 'qual-chan-1')
            self.assertEqual(bad[1], 400)
            self.assertEqual(bad[0], {'error': 'invalid_quality', 'supported': ['all', 'best']})
            self.assertEqual(info_count, 0)
            self.assertEqual(fetch_count, 0)

            with app.test_request_context('/live/u/p/1.m3u8'):
                default_resp = dp.proxy_hls_master(stream_factory, 'http://proxy.test', 'qual-chan-1')
            default_txt = default_resp.get_data(as_text=True)
            self.assertEqual(default_txt.count('#EXT-X-STREAM-INF:'), 3)
            self.assertLess(default_txt.index('BANDWIDTH=3400000'), default_txt.index('BANDWIDTH=1500000'))
            self.assertLess(default_txt.index('BANDWIDTH=1500000'), default_txt.index('BANDWIDTH=1800000'))
            self.assertEqual(default_txt.count('TYPE=AUDIO'), 2)
            self.assertEqual(default_txt.count('TYPE=SUBTITLES'), 1)
            sid_default = default_txt.split('/hls/')[1].split('/')[0]

            with app.test_request_context('/live/u/p/1.m3u8?quality=best'):
                best_resp = dp.proxy_hls_master(stream_factory, 'http://proxy.test', 'qual-chan-1')
            best_txt = best_resp.get_data(as_text=True)
            self.assertEqual(best_txt.count('#EXT-X-STREAM-INF:'), 1)
            self.assertIn('BANDWIDTH=3400000,RESOLUTION=1280x720', best_txt)
            self.assertIn(f'/hls/{sid_default}/video/0.m3u8', best_txt)
            self.assertEqual(best_txt.count('TYPE=AUDIO'), 2)
            self.assertEqual(best_txt.count('TYPE=SUBTITLES'), 1)

            with app.test_request_context('/live/u/p/1.m3u8?quality=all'):
                all_resp = dp.proxy_hls_master(stream_factory, 'http://proxy.test', 'qual-chan-1')
            all_txt = all_resp.get_data(as_text=True)
            self.assertEqual(all_txt.count('#EXT-X-STREAM-INF:'), 3)
            self.assertEqual(all_txt.split('/hls/')[1].split('/')[0], sid_default)

        self.assertEqual(info_count, 1)
        self.assertEqual(fetch_count, 1)

    def test_slice_hls_tracks_keeps_av_aligned_when_audio_segment_overshoots_cutoff(self):
        import dash_proxy as dp

        v_segs = [(4.0, f'v/{i}.m4s', (1000 + i * 4) * 90000) for i in range(10)]
        a_segs = [(4.0, f'a/{i}.m4s', int((1000 + i * 4 + 0.02) * 48000)) for i in range(10)]
        a_segs_head = [(4.0, f'a/{i}.m4s', int((1000 + i * 4 - 0.02) * 48000)) for i in range(10)]

        tail_tracks = {
            'video': [{'timescale': 90000, 'segments': v_segs}],
            'audio': [{'timescale': 48000, 'segments': a_segs}],
        }
        sliced_tail = dp._slice_hls_tracks(tail_tracks, 'tail', 12)
        self.assertEqual(len(sliced_tail['video'][0]['segments']), 3)
        self.assertEqual(len(sliced_tail['audio'][0]['segments']), 3)

        head_tracks = {
            'video': [{'timescale': 90000, 'segments': v_segs}],
            'audio': [{'timescale': 48000, 'segments': a_segs_head}],
        }
        sliced_head = dp._slice_hls_tracks(head_tracks, 'head', 12)
        self.assertEqual(len(sliced_head['video'][0]['segments']), 3)
        self.assertEqual(len(sliced_head['audio'][0]['segments']), 3)
