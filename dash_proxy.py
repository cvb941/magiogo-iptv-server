import atexit
import gzip
import hashlib
import json
import math
import os
import re
import struct
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from bisect import bisect_left
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from flask import Blueprint, Response, abort, current_app, has_app_context, redirect, request, stream_with_context

ET.register_namespace('', 'urn:mpeg:dash:schema:mpd:2011')

dash_proxy = Blueprint('dash_proxy', __name__)
SEGMENT_SESSIONS = {}
SEGMENT_SESSIONS_LOCK = threading.Lock()
SEGMENT_SESSION_TTL_SECONDS = 30 * 60
STALE_SESSION_RETENTION_SECONDS = 24 * 60 * 60
CHANNEL_SESSIONS = {}
CHANNEL_LOCKS = {}
HLS_CACHE = {}
HLS_AUDIO_NAMES = {
    'slo': 'Slovak',
    'slk': 'Slovak',
    'ces': 'Czech',
    'cze': 'Czech',
    'eng': 'English',
    'mul': 'Original',
    'qaa': 'Original',
    'mis': 'Original',
    'ads': 'Audio Description',
}


HLS_REFRESH_SECONDS = 3.0
HLS_MAX_HEAD_BYTES = 4 * 1024 * 1024
RECORDING_ADDRESS_ATTEMPTS = 4


def apply_cors_headers(response):
    # Browser and Smart TV HLS players fetch cross-origin; nothing here relies on cookies.
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, HEAD, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Range, Content-Type, Accept, Origin'
    response.headers['Access-Control-Expose-Headers'] = 'Content-Length, Content-Range'
    return response


@dash_proxy.after_request
def _dash_proxy_cors(response):
    return apply_cors_headers(response)


CDN_ADAPTER = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)


class _SegmentCache:
    """Thread-safe in-memory LRU cache for immutable init segments and recent media segments."""

    INIT_TTL_SECONDS = 1800
    SEGMENT_TTL_SECONDS = 300
    MAX_ITEM_BYTES = 8 * 1024 * 1024

    def __init__(self, max_mb=None):
        if max_mb is None:
            try:
                max_mb = max(0, int(os.environ.get('MAGIO_SEGMENT_CACHE_MB', '48')))
            except ValueError:
                max_mb = 48
        self.max_bytes = max_mb * 1024 * 1024
        self._entries = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, key):
        if self.max_bytes <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            expires, data, headers = item
            if expires <= now:
                del self._entries[key]
                self._bytes -= len(data)
                return None
            self._entries.move_to_end(key)
            return data, headers

    def put(self, key, data, headers, ttl):
        size = len(data)
        if self.max_bytes <= 0 or size == 0 or size > self.MAX_ITEM_BYTES or size > self.max_bytes:
            return
        expires = time.monotonic() + ttl
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= len(old[1])
            while self._bytes + size > self.max_bytes and self._entries:
                _, (_, evicted_data, _) = self._entries.popitem(last=False)
                self._bytes -= len(evicted_data)
            self._entries[key] = (expires, data, dict(headers))
            self._bytes += size

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._bytes = 0


SEGMENT_CACHE = _SegmentCache()
atexit.register(CDN_ADAPTER.close)


def _record(event, amount=1, **fields):
    metrics = current_app.extensions.get('diagnostics') if has_app_context() else None
    if metrics is not None:
        metrics.record(event, amount, **fields)


def session_counts():
    with SEGMENT_SESSIONS_LOCK:
        live = {sid for sid, entry in SEGMENT_SESSIONS.items() if entry['expires'] > time.monotonic()}
        return {'valid_sessions': len(live), 'cached_channels': sum(sid in live for sid in CHANNEL_SESSIONS.values())}


def init_session_cache(app, path, context):
    SEGMENT_CACHE.clear()
    cache = {
        'path': Path(path), 'context': hashlib.sha256(json.dumps(context).encode()).hexdigest(),
        'lock': threading.Lock(), 'written_at': float('-inf'),
    }
    app.extensions['dash_session_cache'] = cache
    try:
        data = json.loads(cache['path'].read_text(encoding='utf-8'))
        if data['version'] != 1 or data['context'] != cache['context']:
            return
        now, wall = time.monotonic(), time.time()
        sessions = {}
        for sid, entry in data['sessions'].items():
            remaining = float(entry['expires']) - wall
            if not math.isfinite(remaining) or remaining + STALE_SESSION_RETENTION_SECONDS <= 0:
                continue
            url = urlsplit(entry['manifest_url'])
            if uuid.UUID(sid).hex != sid or url.scheme not in ('http', 'https') or not url.netloc:
                raise ValueError('Invalid cached session')
            if not isinstance(entry['user_agent'], str) or not isinstance(entry['origins'], list) or not entry['origins']:
                raise ValueError('Invalid cached session')
            if any(urlsplit(origin).scheme not in ('http', 'https') or not urlsplit(origin).netloc for origin in entry['origins']):
                raise ValueError('Invalid cached origin')
            cookies = requests.cookies.RequestsCookieJar()
            for values in entry['cookies']:
                values = dict(values)
                values['rest'] = values.pop('_rest', {})
                cookies.set_cookie(Cookie(**values))
            sessions[sid] = {
                'manifest_url': entry['manifest_url'], 'user_agent': entry['user_agent'],
                'origins': entry['origins'], 'cookies': cookies,
                'expires': now + min(remaining, SEGMENT_SESSION_TTL_SECONDS),
                'manifest': b'', 'manifest_time': float('-inf'),
                'live_windows': entry.get('live_windows', {}), 'live': bool(entry.get('live', True)),
            }
            if entry.get('hls') is not None:
                sessions[sid]['hls'] = _restored_hls(entry['hls'])
        channels = {(channel, public_url): sid for channel, public_url, sid in data['channels'] if sid in sessions}
        with SEGMENT_SESSIONS_LOCK:
            SEGMENT_SESSIONS.update(sessions)
            CHANNEL_SESSIONS.update(channels)
        app.logger.info('Restored %d DASH sessions', len(sessions))
        if sessions:
            with app.app_context():
                _record('sessions_restored', len(sessions))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as error:
        with app.app_context():
            _record('cache_errors', error_type=type(error).__name__)
        app.logger.warning('Could not restore DASH session cache')


def _restored_hls(hls):
    if (not isinstance(hls, dict) or not isinstance(hls.get('t0'), (int, float)) or not math.isfinite(hls['t0'])
            or not isinstance(hls.get('live'), bool) or not isinstance(hls.get('started_dynamic'), bool)
            or urlsplit(hls.get('public_url', '')).scheme not in ('http', 'https')):
        raise ValueError('Invalid cached HLS session')
    return {name: hls[name] for name in ('t0', 'live', 'started_dynamic', 'public_url')}


def _drop_expired_sessions(now):
    """Forget expired segment sessions; the caller holds SEGMENT_SESSIONS_LOCK."""
    for expired_sid in [key for key, value in SEGMENT_SESSIONS.items()
                        if value['expires'] + STALE_SESSION_RETENTION_SECONDS <= now
                        or (value['expires'] <= now and key not in CHANNEL_SESSIONS.values())]:
        del SEGMENT_SESSIONS[expired_sid]
        HLS_CACHE.pop(expired_sid, None)
        CHANNEL_LOCKS.pop(('hls_sid', expired_sid), None)
    for channel in [key for key, value in CHANNEL_SESSIONS.items() if value not in SEGMENT_SESSIONS]:
        del CHANNEL_SESSIONS[channel]


def _persist_sessions(force=False):
    cache = current_app.extensions.get('dash_session_cache')
    if cache is None:
        return
    with cache['lock']:
        now, wall = time.monotonic(), time.time()
        if not force and now - cache['written_at'] < 30:
            return
        with SEGMENT_SESSIONS_LOCK:
            sessions = {
                sid: {'manifest_url': entry['manifest_url'], 'user_agent': entry['user_agent'],
                      'origins': list(entry['origins']), 'cookies': [dict(cookie.__dict__) for cookie in entry['cookies']],
                      'live_windows': entry.get('live_windows', {}), 'live': entry.get('live', True),
                      'hls': entry.get('hls'), 'expires': wall + entry['expires'] - now}
                for sid, entry in SEGMENT_SESSIONS.items()
                if entry['expires'] + STALE_SESSION_RETENTION_SECONDS > now
                and (entry['expires'] > now or sid in CHANNEL_SESSIONS.values())
            }
            channels = [[*key, sid] for key, sid in CHANNEL_SESSIONS.items() if sid in sessions]
        temporary = None
        try:
            cache['path'].parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=cache['path'].parent, delete=False) as output:
                temporary = output.name
                json.dump({'version': 1, 'context': cache['context'], 'sessions': sessions, 'channels': channels}, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, cache['path'])
            cache['written_at'] = now
        except (OSError, TypeError, ValueError) as error:
            _record('cache_errors', error_type=type(error).__name__)
            current_app.logger.warning('Could not persist DASH session cache')
        finally:
            if temporary is not None:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    pass


def _invalidate_session(sid):
    with SEGMENT_SESSIONS_LOCK:
        keys = [key for key, value in CHANNEL_SESSIONS.items() if value == sid]
        for key in keys:
            del CHANNEL_SESSIONS[key]
    if keys:
        _record('sessions_invalidated')
        _persist_sessions(force=True)


class _CDNSession(requests.Session):
    def request(self, method, url, **kwargs):
        _record('cdn_requests')
        try:
            response = super().request(method, url, **kwargs)
        except requests.RequestException as error:
            _record('cdn_errors', error_type=type(error).__name__)
            raise
        if response.status_code >= 400:
            _record('cdn_errors', status=response.status_code)
        return response

    def get_adapter(self, url):
        # Borrow the shared pool without sharing cookies or closing it with this session.
        if url.lower().startswith(('http://', 'https://')):
            return CDN_ADAPTER
        return super().get_adapter(url)


def _scale_archive_timeline(template, namespace):
    if not template.get('timescale'):
        return
    fields = [(element, name) for element, names in
              [(template, ('timescale', 'presentationTimeOffset'))] +
              [(s, ('t', 'd')) for s in template.findall(f'{namespace}SegmentTimeline/{namespace}S')]
              for name in names if name in element.attrib]
    values = [int(element.get(name)) for element, name in fields]
    factor = 1
    while max(values) // factor > (2**63 - 1) // 1000:
        factor *= 10
    urls = ('media', 'initialization', 'index', 'bitstreamSwitching')
    if factor == 1 or any(value % factor for value in values) or any('$Time%' in template.get(name, '') for name in urls):
        return
    # FFmpeg multiplies timeline ticks by 1000 when seeking; epoch-based video ticks overflow int64.
    for (element, name), value in zip(fields, values):
        element.set(name, str(value // factor))
    for name in urls:
        if name in template.attrib:
            template.set(name, template.get(name).replace('$Time$', '$Time$' + '0' * (len(str(factor)) - 1)))


def _timeline_tracks(root, namespace):
    """Expand each $Time$-addressed SegmentTimeline into (timeline, timescale, [(t, d), ...])."""
    tracks = []
    for template in root.findall('.//' + namespace + 'SegmentTemplate'):
        timescale_str = template.get('timescale')
        timeline = template.find(namespace + 'SegmentTimeline')
        # Rebuilt S elements keep only t and d, which $Number$ addressing would not survive.
        if not timescale_str or timeline is None or '$Time$' not in template.get('media', ''):
            continue
        timescale = int(timescale_str)
        if timescale <= 0:
            continue
        segs = []
        cur = 0
        for segment in timeline.findall(namespace + 'S'):
            repeat = int(segment.get('r', 0))
            if repeat < 0:
                return []
            if 't' in segment.attrib:
                cur = int(segment.get('t'))
            duration = int(segment.get('d'))
            for _ in range(repeat + 1):
                segs.append((cur, duration))
                cur += duration
        if segs:
            tracks.append((timeline, timescale, segs))
    return tracks


def _trim_live_timelines(root, namespace, max_seconds=45):
    """Keep live SegmentTimeline strictly under FFmpeg dashdec's 60s live-edge offset.

    FFmpeg's dashdec.c calculates the starting segment in n_timelines mode as
    (timeline_end - 60 * timescale). When video sums to exactly 60.000s while
    48kHz audio oscillates between 59.989s and 60.011s, FFmpeg picks segment 1
    for video and segment 0 for audio (one segment of A/V skew). Trimming every
    timeline to the same number of trailing segments, <= max_seconds, makes all
    AdaptationSets start on the same segment when, as on Magio, the tracks share
    segment boundaries.
    """
    tracks = _timeline_tracks(root, namespace)
    if not tracks or max(sum(d for _, d in segs) / ts for _, ts, segs in tracks) < 55:
        return
    min_len = min(len(segs) for _, _, segs in tracks)
    keep = 2
    for candidate in range(min_len, 1, -1):
        if all(sum(d for _, d in segs[-candidate:]) / ts <= max_seconds for _, ts, segs in tracks):
            keep = candidate
            break
    for timeline, _, segs in tracks:
        trimmed = segs[-keep:]
        for child in list(timeline):
            timeline.remove(child)
        for idx, (t, d) in enumerate(trimmed):
            elem = ET.SubElement(timeline, namespace + 'S')
            if idx == 0:
                elem.set('t', str(t))
            elem.set('d', str(d))


def _start_over_as_recording(root, namespace):
    """Serve start-over as VOD: FFmpeg plays a dynamic MPD from its live edge, not the programme start."""
    tracks = _timeline_tracks(root, namespace)
    if not tracks:
        return
    root.set('type', 'static')
    for attr in ('minimumUpdatePeriod', 'timeShiftBufferDepth', 'publishTime', 'suggestedPresentationDelay'):
        root.attrib.pop(attr, None)
    if not root.get('mediaPresentationDuration'):
        root.set('mediaPresentationDuration', f'PT{max(sum(d for _, d in segs) / ts for _, ts, segs in tracks):.3f}S')


def _rewrite_manifest(content, manifest_url, proxy_base, origins, live_windows=None, prefer_best=False, live=True):
    root = ET.fromstring(content)
    namespace = root.tag[:-3] if root.tag.endswith('}MPD') else ''
    if root.tag != namespace + 'MPD':
        raise ValueError('Expected an MPD')
    if root.get('type') == 'dynamic':
        # Magio serves start-over as a dynamic ARCHIVE manifest spanning the whole programme so far.
        (_trim_live_timelines if live else _start_over_as_recording)(root, namespace)
        for adaptation in root.findall('.//' + namespace + 'AdaptationSet') if prefer_best else []:
            representations = adaptation.findall(namespace + 'Representation')
            if len(representations) > 1 and any(rep.get('height') for rep in representations):
                best = max(representations, key=lambda rep: (int(rep.get('height', 0)), int(rep.get('bandwidth', 0))))
                for representation in representations:
                    if representation is not best:
                        adaptation.remove(representation)
        if live_windows is not None:
            for template in root.findall('.//' + namespace + 'SegmentTemplate'):
                track = re.search(r'Fragments\(([^=]+)=\$Time\$\)', template.get('media', ''))
                if track is None:
                    continue
                end, last = 0, None
                for segment in template.findall(namespace + 'SegmentTimeline/' + namespace + 'S'):
                    repeat = int(segment.get('r', 0))
                    if repeat < 0:
                        last = None
                        break
                    duration = int(segment.get('d'))
                    last = int(segment.get('t', end)) + duration * repeat
                    end = last + duration
                if last is not None:
                    live_windows[track[1]] = last
    if root.get('type', 'static') == 'static':
        for template in root.findall('.//' + namespace + 'SegmentTemplate'):
            _scale_archive_timeline(template, namespace)

    def proxy_url(url):
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.netloc:
            raise ValueError('Unsupported segment URL')
        origin = f'{parts.scheme}://{parts.netloc}'
        if origin not in origins:
            origins.append(origin)
        path = urlunsplit(('', '', parts.path or '/', parts.query, parts.fragment))
        return f'{proxy_base}{origins.index(origin)}{path}'

    url_attributes = {
        'SegmentTemplate': ('media', 'initialization', 'index', 'bitstreamSwitching'),
        'SegmentURL': ('media', 'index'),
        'Initialization': ('sourceURL',),
        'RepresentationIndex': ('sourceURL',),
        'BitstreamSwitching': ('sourceURL',),
    }
    stack = [(root, manifest_url)]
    while stack:
        element, base = stack.pop()
        bases = element.findall(namespace + 'BaseURL')
        if len(bases) > 1 or '{http://www.w3.org/XML/1998/namespace}base' in element.attrib:
            raise ValueError('Unsupported base URL inheritance')
        if bases:
            base = urljoin(base, (bases[0].text or '').strip())
            bases[0].text = proxy_url(base)
        elif element is root:
            element.insert(0, ET.Element(namespace + 'BaseURL'))
            element[0].text = proxy_url(urljoin(base, '.'))

        for attribute in url_attributes.get(element.tag.removeprefix(namespace), ()):
            value = element.get(attribute)
            if not value:
                continue
            parts = urlsplit(value)
            if parts.scheme or parts.netloc:
                element.set(attribute, proxy_url(urljoin(base, value)))
            elif parts.path.startswith('/') or '..' in parts.path.split('/'):
                # These depend on the representation's inherited base URL.
                raise ValueError('Unsupported segment URL inheritance')
        stack.extend((child, base) for child in element if child.tag != namespace + 'BaseURL')

    # Keep live manifest refreshes on /channel, where cookies are captured again.
    for location in root.findall(namespace + 'Location'):
        root.remove(location)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def _parse_quality_arg():
    quality = request.args.get('quality', 'all')
    if quality not in ('all', 'best'):
        return None, ({'error': 'invalid_quality', 'supported': ['all', 'best']}, 400)
    return quality == 'best', None


def proxy_manifest(stream_info, public_url, channel_id=None):
    prefer_best, error = _parse_quality_arg()
    if error is not None:
        return error
    key = (str(channel_id) + ('|best' if prefer_best else ''), public_url) if channel_id is not None else None
    with SEGMENT_SESSIONS_LOCK:
        lock = CHANNEL_LOCKS.setdefault(key, threading.Lock()) if key is not None else threading.Lock()
    with lock:
        return _fetch_manifest(stream_info, public_url, key, prefer_best)


def _needs_another_address(error, stream_info, info, attempts):
    """Whether to ask Magio for a new address of a recording whose manifest failed with ``error``.

    Magio signs addresses to two copies of a recording at random. One of them can be broken: its
    addresses always answer 404, while the next address may lead to the good copy.
    """
    status = getattr(getattr(error, 'response', None), 'status_code', None)
    if status != 404 or attempts <= 1 or getattr(info, 'live', True) or not callable(stream_info):
        return False
    current_app.logger.warning('Recording address answered 404; asking Magio for another')
    return True


def _fetch_manifest(stream_info, public_url, key, prefer_best=False, attempts=RECORDING_ADDRESS_ATTEMPTS):
    now = time.monotonic()
    with SEGMENT_SESSIONS_LOCK:
        sid = CHANNEL_SESSIONS.get(key)
        cached = SEGMENT_SESSIONS.get(sid)
        source_sid = None
        if key is not None and (cached is None or cached['expires'] <= now):
            source_sid, source = max(
                ((candidate_sid, SEGMENT_SESSIONS[candidate_sid])
                 for (channel, _), candidate_sid in CHANNEL_SESSIONS.items()
                 if str(channel).removesuffix('|best') == key[0].removesuffix('|best')
                 and candidate_sid in SEGMENT_SESSIONS),
                key=lambda candidate: candidate[1]['expires'], default=(None, None),
            )
            if source is not None and source_sid != sid:
                cached = dict(source, manifest_time=float('-inf'))
                sid = uuid.uuid4().hex
            else:
                source_sid = None
        if cached and cached['expires'] + STALE_SESSION_RETENTION_SECONDS <= now:
            cached = None
        if cached:
            _record('session_cache_hits')
            if cached['expires'] > now and now - cached['manifest_time'] < 2:
                cached['expires'] = now + SEGMENT_SESSION_TTL_SECONDS
                _record('manifest_cache_hits')
                return Response(cached['manifest'], mimetype='application/dash+xml')

    if cached:
        url, user_agent, live = cached['manifest_url'], cached['user_agent'], cached.get('live', True)
        origins = list(cached['origins'])
    else:
        info = stream_info() if callable(stream_info) else stream_info
        if info.manifest_type != 'mpd':
            return redirect(info.url, code=303)
        url, user_agent, live = info.url, info.user_agent, getattr(info, 'live', True)
        sid, origins = uuid.uuid4().hex, []

    try:
        with _CDNSession() as session:
            if cached:
                session.cookies.update(cached['cookies'])
            with session.get(url, headers={'User-Agent': user_agent}, timeout=10) as upstream:
                upstream.raise_for_status()
                live_windows = {}
                manifest = _rewrite_manifest(
                    upstream.content, upstream.url,
                    f'{public_url.rstrip("/")}/segproxy/{sid}/', origins, live_windows, prefer_best, live,
                )
                cookies = session.cookies.copy()
                manifest_url = upstream.url
    except requests.RequestException as error:
        current_app.logger.warning('DASH manifest fetch failed: %s', type(error).__name__)
        if cached:
            _invalidate_session(source_sid or sid)
            return _fetch_manifest(stream_info, public_url, key, prefer_best)
        if _needs_another_address(error, stream_info, info, attempts):
            return _fetch_manifest(stream_info, public_url, key, prefer_best, attempts - 1)
        abort(502)
    except (ET.ParseError, ValueError) as error:
        _record('cdn_errors', error_type=type(error).__name__)
        current_app.logger.warning('DASH manifest fallback: %s', error)
        if cached:
            _invalidate_session(source_sid or sid)
            return _fetch_manifest(stream_info, public_url, key, prefer_best)
        return redirect(url, code=303)

    now = time.monotonic()
    with SEGMENT_SESSIONS_LOCK:
        _drop_expired_sessions(now)
        SEGMENT_SESSIONS[sid] = {
            'origins': origins, 'cookies': cookies, 'user_agent': user_agent,
            'expires': now + SEGMENT_SESSION_TTL_SECONDS,
            'manifest_url': manifest_url, 'manifest': manifest, 'manifest_time': now,
            'live_windows': live_windows, 'live': live,
        }
        if key is not None:
            CHANNEL_SESSIONS[key] = sid
    if not cached or source_sid is not None:
        _record('sessions_created')
    _persist_sessions(force=True)
    return Response(manifest, mimetype='application/dash+xml')



def _extract_mdhd_timescale(buf):
    """Extract mdhd timescale from an fMP4 init segment."""
    stack = [(0, len(buf))]
    while stack:
        pos, end = stack.pop()
        while pos + 8 <= end:
            size, btype = struct.unpack('>I4s', buf[pos:pos + 8])
            if size < 8 or pos + size > end:
                break
            if btype in (b'moov', b'trak', b'mdia'):
                stack.append((pos + 8, pos + size))
            elif btype == b'mdhd':
                ver = buf[pos + 8]
                if ver == 0 and pos + 24 <= end:
                    return struct.unpack('>I', buf[pos + 20:pos + 24])[0]
                if ver == 1 and pos + 32 <= end:
                    return struct.unpack('>I', buf[pos + 28:pos + 32])[0]
            pos += size
    return None


def _moof_end(buf):
    """Return where the first moof box ends, 0 if a media box comes first, or None if more bytes are needed."""
    pos = 0
    while pos + 8 <= len(buf):
        size, btype = struct.unpack('>I4s', buf[pos:pos + 8])
        if size < 8 or btype == b'mdat':
            return pos
        if pos + size > len(buf):
            return None
        if btype == b'moof':
            return pos + size
        pos += size
    return None


def _rebase_moof_tfdt(buf, t0_seconds, timescale):
    """Subtract t0_seconds * timescale from every tfdt box in leading moof box(es)."""
    t0_seconds = Decimal(str(t0_seconds))
    if not timescale or t0_seconds <= 0:
        return buf
    offset_ticks = int((t0_seconds * timescale).to_integral_value())
    out = bytearray(buf)
    pos = 0
    end = len(out)
    while pos + 8 <= end:
        size, btype = struct.unpack('>I4s', out[pos:pos + 8])
        if size < 8 or pos + size > end:
            break
        if btype == b'moof':
            tpos = pos + 8
            mend = pos + size
            while tpos + 8 <= mend:
                tsize, ttype = struct.unpack('>I4s', out[tpos:tpos + 8])
                if tsize < 8 or tpos + tsize > mend:
                    break
                if ttype == b'traf':
                    ipos = tpos + 8
                    tend = tpos + tsize
                    while ipos + 8 <= tend:
                        isize, itype = struct.unpack('>I4s', out[ipos:ipos + 8])
                        if isize < 8 or ipos + isize > tend:
                            break
                        if itype == b'tfdt' and ipos + 16 <= tend:
                            ver = out[ipos + 8]
                            if ver == 1 and ipos + 20 <= tend:
                                bmdt = struct.unpack('>Q', out[ipos + 12:ipos + 20])[0]
                                new_bmdt = max(0, bmdt - offset_ticks)
                                struct.pack_into('>Q', out, ipos + 12, new_bmdt)
                            elif ver == 0:
                                bmdt = struct.unpack('>I', out[ipos + 12:ipos + 16])[0]
                                new_bmdt = max(0, bmdt - offset_ticks)
                                struct.pack_into('>I', out, ipos + 12, new_bmdt)
                        ipos += isize
                tpos += tsize
        pos += size
    return bytes(out)


TTML_CLOCK_TIME = re.compile(rb'(\b(?:begin|end)\s*=\s*["\'])(\d{2,}):(\d\d):(\d\d)(?:\.(\d+))?')


def _rebase_ttml_times(buf, t0_seconds):
    """Subtract t0_seconds from epoch-based TTML cue times, which moving tfdt leaves untouched.

    Every time keeps its length (hours are zero-padded), so no MP4 box size changes.
    """
    t0_seconds = Decimal(str(t0_seconds))

    def shift(match):
        prefix, hours, minutes, seconds, fraction = match.groups()
        unit = 10 ** len(fraction or b'')
        whole = int(hours) * 3600 + int(minutes) * 60 + int(seconds)
        if whole <= 86400:  # Already relative, like the timelines that are not rebased.
            return match[0]
        ticks = max(0, whole * unit + int(fraction or 0) - int((t0_seconds * unit).to_integral_value()))
        whole, ticks = divmod(ticks, unit)
        text = f'{whole // 3600:0{len(hours)}d}:{whole // 60 % 60:02d}:{whole % 60:02d}'
        if fraction:
            text += f'.{ticks:0{len(fraction)}d}'
        return prefix + text.encode()

    return TTML_CLOCK_TIME.sub(shift, buf)


@dash_proxy.route('/segproxy/<sid>/<int:origin_id>/', defaults={'subpath': ''}, methods=['GET', 'HEAD', 'OPTIONS'])
@dash_proxy.route('/segproxy/<sid>/<int:origin_id>/<path:subpath>', methods=['GET', 'HEAD', 'OPTIONS'])
def segment_proxy(sid, origin_id, subpath):
    if request.method == 'OPTIONS':
        return Response(status=204)
    now = time.monotonic()
    with SEGMENT_SESSIONS_LOCK:
        session_info = SEGMENT_SESSIONS.get(sid)
        if session_info is None:
            return Response(status=404)
        if session_info['expires'] <= now:
            return Response(status=410)
        if origin_id >= len(session_info['origins']):
            return Response(status=404)
        session_info['expires'] = now + SEGMENT_SESSION_TTL_SECONDS

    target_url = session_info['origins'][origin_id] + '/' + subpath
    fragment = re.search(r'/Fragments\(([^=]+)=(\d+)\)', subpath)
    if fragment and int(fragment[2]) > session_info.get('live_windows', {}).get(fragment[1], float('inf')):
        # DASH demuxers can request an unlisted future fragment and then replay it on reload.
        time.sleep(.5)
        return Response(status=404, headers={'Retry-After': '1'})
    hls_kind = request.args.get('_hls_kind')
    hls_init = request.args.get('_hls_init') == '1'
    try:
        hls_t0 = Decimal(request.args['_hls_t0']) if '_hls_t0' in request.args else None
        hls_timescale = int(request.args.get('_hls_ts', 0))
        if hls_t0 is not None and not hls_t0.is_finite():
            raise ValueError('non-finite t0')
    except (InvalidOperation, ValueError):
        return Response(status=400)
    query = request.query_string.decode('ascii')
    if '_hls_' in query:
        # Keep CDN parameters byte for byte; signed tokens must not be re-encoded.
        query = '&'.join(part for part in query.split('&') if not part.startswith('_hls_'))
    if query:
        target_url += '?' + query
    return _proxy_upstream_segment(
        sid, session_info, target_url,
        hls_kind=hls_kind, hls_init=hls_init, hls_t0=hls_t0, hls_timescale=hls_timescale,
    )


def _proxy_upstream_segment(sid, session_info, target_url, hls_kind=None, hls_init=False, hls_t0=None, hls_timescale=0):
    cacheable = request.method == 'GET' and 'Range' not in request.headers and SEGMENT_CACHE.max_bytes > 0
    cache_key = (target_url, str(hls_t0) if hls_t0 else '', bool(hls_init))
    if cacheable:
        cached = SEGMENT_CACHE.get(cache_key)
        if cached is not None:
            _record('segment_cache_hits')
            return Response(cached[0], status=200, headers=cached[1])

    headers = {'User-Agent': session_info['user_agent'], 'Accept-Encoding': 'identity'}
    headers.update((name, request.headers[name]) for name in ('Range', 'If-Range') if name in request.headers)
    upstream = None
    for attempt in range(2):
        try:
            with _CDNSession() as session:
                upstream = session.get(target_url, cookies=session_info['cookies'], headers=headers, stream=True, timeout=15)
        except requests.RequestException:
            if attempt == 0:
                time.sleep(0.15)
                continue
            abort(502)
        if upstream.status_code in (502, 503, 504) and attempt == 0:
            upstream.close()
            time.sleep(0.15)
            continue
        break

    if upstream.status_code in (401, 403, 410):
        _invalidate_session(sid)
    else:
        _persist_sessions()

    resp_headers = {}
    for name in ('Content-Type', 'Content-Range', 'Accept-Ranges', 'ETag', 'Last-Modified'):
        if name in upstream.headers:
            resp_headers[name] = upstream.headers[name]
    if 'Content-Length' in upstream.headers and not upstream.headers.get('Content-Encoding'):
        resp_headers['Content-Length'] = upstream.headers['Content-Length']

    ttl = SEGMENT_CACHE.INIT_TTL_SECONDS if hls_init else SEGMENT_CACHE.SEGMENT_TTL_SECONDS
    store_in_cache = cacheable and upstream.status_code == 200

    def chunks():
        buf = bytearray() if store_in_cache else None
        too_large = False
        completed = False
        try:
            if hls_init and hls_kind and upstream.status_code == 200:
                data = upstream.content
                ts = _extract_mdhd_timescale(data)
                if ts:
                    with SEGMENT_SESSIONS_LOCK:
                        entry = HLS_CACHE.get(sid)
                        if entry is not None:
                            entry.setdefault('timescales', {})[hls_kind] = ts
                if buf is not None and len(data) <= SEGMENT_CACHE.MAX_ITEM_BYTES:
                    buf.extend(data)
                elif buf is not None:
                    too_large = True
                yield data
                completed = True
                return
            if hls_t0 and hls_kind and upstream.status_code == 200:
                with SEGMENT_SESSIONS_LOCK:
                    entry = HLS_CACHE.get(sid) or {}
                    ts = entry.get('timescales', {}).get(hls_kind) or hls_timescale
                it = upstream.iter_content(chunk_size=65536)
                if hls_kind == 'subtitles':
                    # Small, and a cue time may straddle two chunks: rewrite the segment as a whole.
                    it = iter([_rebase_ttml_times(b''.join(it), hls_t0)])
                head = b''
                for chunk in it:
                    head += chunk
                    if _moof_end(head) is not None or len(head) >= HLS_MAX_HEAD_BYTES:
                        break
                if head:
                    rebased = _rebase_moof_tfdt(head, hls_t0, ts)
                    if buf is not None:
                        if len(buf) + len(rebased) <= SEGMENT_CACHE.MAX_ITEM_BYTES:
                            buf.extend(rebased)
                        else:
                            too_large = True
                    yield rebased
                for chunk in it:
                    if buf is not None and not too_large:
                        if len(buf) + len(chunk) <= SEGMENT_CACHE.MAX_ITEM_BYTES:
                            buf.extend(chunk)
                        else:
                            too_large = True
                    yield chunk
                completed = True
                return
            for chunk in upstream.iter_content(chunk_size=65536):
                if buf is not None and not too_large:
                    if len(buf) + len(chunk) <= SEGMENT_CACHE.MAX_ITEM_BYTES:
                        buf.extend(chunk)
                    else:
                        too_large = True
                yield chunk
            completed = True
        except requests.RequestException as error:
            _record('cdn_errors', error_type=type(error).__name__)
            raise
        finally:
            upstream.close()
            if completed and buf is not None and not too_large and len(buf) > 0:
                SEGMENT_CACHE.put(cache_key, bytes(buf), resp_headers, ttl)

    response = Response(stream_with_context(chunks()), status=upstream.status_code)
    for name, value in resp_headers.items():
        response.headers[name] = value
    response.call_on_close(upstream.close)
    return response


def _parse_hls_tracks(content, manifest_url, proxy_base=None, origins=None, t0=None):
    """Translate a raw DASH MPD into HLS v7 fMP4 video/audio track descriptors.

    All tracks are rebased by one shared t0 so audio and video stay aligned. Pass a session's
    t0 back in on refresh: it must not move while a live window slides.
    """
    root = ET.fromstring(content)
    namespace = root.tag[:root.tag.index('}') + 1] if root.tag.startswith('{') else ''
    is_dynamic = root.get('type') == 'dynamic'

    def validate_url(url):
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.netloc:
            raise ValueError('Unsupported segment URL')
        if origins is not None:
            origin = urlunsplit((parts.scheme, parts.netloc, '', '', ''))
            if origin not in origins:
                origins.append(origin)
        return url

    mpd_base = manifest_url
    base_el = root.find(namespace + 'BaseURL')
    if base_el is not None and base_el.text:
        mpd_base = urljoin(manifest_url, base_el.text.strip())

    found = []
    for aset in root.findall('.//' + namespace + 'AdaptationSet'):
        ctype = (aset.get('contentType') or '').lower()
        mime = (aset.get('mimeType') or '').lower()
        aset_codecs = (aset.get('codecs') or '').lower()
        if 'video' in ctype or 'video' in mime:
            kind = 'video'
        elif 'audio' in ctype or 'audio' in mime:
            kind = 'audio'
        elif (ctype in ('text', 'subtitles') or 'vtt' in mime or 'ttml' in mime
              or 'text/' in mime or aset_codecs.startswith(('wvtt', 'stpp'))):
            kind = 'subtitles'
        else:
            continue

        aset_base = mpd_base
        aset_base_el = aset.find(namespace + 'BaseURL')
        if aset_base_el is not None and aset_base_el.text:
            aset_base = urljoin(mpd_base, aset_base_el.text.strip())

        reps = aset.findall(namespace + 'Representation')
        if not reps:
            continue
        selected_reps = reps if kind == 'video' else [max(reps, key=lambda r: int(r.get('bandwidth') or 0))]
        seen_video = set()
        for rep in selected_reps:
            rep_base = aset_base
            rep_base_el = rep.find(namespace + 'BaseURL')
            if rep_base_el is not None and rep_base_el.text:
                rep_base = urljoin(aset_base, rep_base_el.text.strip())

            st = rep.find(namespace + 'SegmentTemplate')
            if st is None:
                st = aset.find(namespace + 'SegmentTemplate')
            if st is None:
                continue
            tl = st.find(namespace + 'SegmentTimeline')
            if tl is None:
                continue

            timescale = int(st.get('timescale') or 1)
            bw = rep.get('bandwidth') or '0'
            rid = rep.get('id') or ''
            init_tpl = (st.get('initialization') or '').replace('$RepresentationID$', rid).replace('$Bandwidth$', bw)
            media_tpl = (st.get('media') or '').replace('$RepresentationID$', rid).replace('$Bandwidth$', bw)
            if not media_tpl or (kind != 'subtitles' and not init_tpl):
                continue

            codecs = rep.get('codecs') or aset.get('codecs') or ''
            bw_int = int(bw) if bw.isdigit() else 0
            if kind == 'video':
                vkey = (bw_int, rep.get('width'), rep.get('height'), codecs)
                if vkey in seen_video:
                    continue
                seen_video.add(vkey)

            timeline = []
            t = 0
            for s in tl.findall(namespace + 'S'):
                if s.get('t') is not None:
                    t = int(s.get('t'))
                dur_val = int(s.get('d'))
                for _ in range(max(0, int(s.get('r') or 0)) + 1):
                    timeline.append((t, dur_val))
                    t += dur_val
            if not timeline:
                continue

            lang = (aset.get('lang') or '').lower()
            default_name = 'Subtitles' if kind == 'subtitles' else 'Audio'
            init_url = validate_url(urljoin(rep_base, init_tpl)) if init_tpl else None
            media_url_template = validate_url(urljoin(rep_base, media_tpl))
            found.append((kind, timescale, timeline, {
                'init_url': init_url,
                'media_url_template': media_url_template,
                'timescale': timescale,
                '_timeline': timeline,
                'bandwidth': bw_int,
                'codecs': codecs,
                'width': rep.get('width'),
                'height': rep.get('height'),
                'lang': lang,
                'name': HLS_AUDIO_NAMES.get(lang, lang.upper() if lang else default_name),
            }))

    if not any(kind == 'video' for kind, *_ in found):
        raise ValueError('No video tracks in DASH manifest')
    if t0 is None:
        av_found = [item for item in found if item[0] in ('video', 'audio')]
        t0 = min(Decimal(timeline[0][0]) / timescale for _, timescale, timeline, _ in av_found)
        # Only epoch-based timelines need rebasing; ones that already start near zero stay as they are.
        t0 = float(t0) if t0 > 86400 else 0.0

    videos, audios, subtitles = [], [], []
    for kind, timescale, timeline, track in found:
        if kind == 'video':
            videos.append(track)
        elif kind == 'audio':
            audios.append(track)
        else:
            subtitles.append(track)
    videos.sort(key=lambda v: (int(v.get('height') or 0), v['bandwidth']), reverse=True)
    result = {'video': videos, 'audio': audios, 'subtitles': subtitles}
    for kind, items in result.items():
        for track_idx, track in enumerate(items):
            ts = track['timescale']
            timeline = track.pop('_timeline')
            # Relative to /hls/<sid>/<kind>/<track_idx>.m3u8 to keep playlists compact.
            track['init'] = f'{track_idx}/init.mp4' if track.get('init_url') else None
            track['segments'] = [
                (duration / ts, f'{track_idx}/{start}.m4s', start)
                for start, duration in timeline
            ]
    return result, is_dynamic, t0


def _hls_sequences(previous, tracks):
    """Number each track's first segment so the count keeps going while a live window slides."""
    sequences = {}
    for kind, items in tracks.items():
        for index, track in enumerate(items):
            starts = [start for _, _, start in track['segments']]
            first = 0
            if (kind, index) in previous:
                previous_first, previous_starts = previous[(kind, index)]
                first = previous_first + bisect_left(previous_starts, starts[0])
            sequences[(kind, index)] = (first, starts)
    return sequences


def _render_hls_master(tracks, public_url, sid, prefer_best=False):
    base = public_url.rstrip('/')
    lines = ['#EXTM3U', '#EXT-X-VERSION:7', '#EXT-X-INDEPENDENT-SEGMENTS']
    audios = tracks['audio']
    subtitles = tracks.get('subtitles') or []
    default_idx = next((i for i, a in enumerate(audios) if a['lang'] in ('slo', 'slk')), 0)
    audio_codecs = audios[default_idx]['codecs'] if audios else ''
    for i, a in enumerate(audios):
        is_def = 'YES' if i == default_idx else 'NO'
        lang_attr = f',LANGUAGE="{a["lang"]}"' if a['lang'] else ''
        lines.append(
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="{a["name"]}"{lang_attr},'
            f'DEFAULT={is_def},AUTOSELECT=YES,URI="{base}/hls/{sid}/audio/{i}.m3u8"'
        )
    for i, s in enumerate(subtitles):
        lang_attr = f',LANGUAGE="{s["lang"]}"' if s['lang'] else ''
        lines.append(
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{s["name"]}"{lang_attr},'
            f'DEFAULT=NO,AUTOSELECT=YES,URI="{base}/hls/{sid}/subtitles/{i}.m3u8"'
        )
    videos = tracks['video'][:1] if prefer_best else tracks['video']
    for i, v in enumerate(videos):
        codecs = ','.join(c for c in (v['codecs'], audio_codecs) if c)
        attrs = [f'BANDWIDTH={v["bandwidth"] or 3400000}']
        if v.get('width') and v.get('height'):
            attrs.append(f'RESOLUTION={v["width"]}x{v["height"]}')
        if codecs:
            attrs.append(f'CODECS="{codecs}"')
        if audios:
            attrs.append('AUDIO="audio"')
        if subtitles:
            attrs.append('SUBTITLES="subs"')
        lines.append(f'#EXT-X-STREAM-INF:{",".join(attrs)}')
        lines.append(f'{base}/hls/{sid}/video/{i}.m3u8')
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _slice_hls_tracks(tracks, mode, seconds):
    """Slice video/audio track segments to ``tail`` or ``head`` seconds while keeping A/V aligned."""
    if mode == 'full' or seconds <= 0:
        return tracks
    video_tracks = tracks.get('video') or []
    if not video_tracks or not video_tracks[0].get('segments'):
        return tracks
    v_track = video_tracks[0]
    v_ts = v_track['timescale']
    v_segs = v_track['segments']
    if mode == 'tail':
        end_sec = max((start / v_ts) + dur for dur, _, start in v_segs)
        cutoff = end_sec - seconds
        kept_v = [seg for seg in v_segs if (seg[2] / v_ts) + seg[0] > cutoff]
        if not kept_v:
            return tracks
        v_first = kept_v[0][2] / v_ts
        # Match audio/subtitles by segment midpoint against the kept video boundary so
        # AAC frame-rounding drift (a few ms past the cutoff) cannot pull in an extra 4 s segment.
        keep = lambda dur, start, ts: (start / ts) + (dur * 0.5) >= v_first
    elif mode == 'head':
        start_sec = v_segs[0][2] / v_ts
        limit = start_sec + seconds
        kept_v = [seg for seg in v_segs if (seg[2] / v_ts) < limit]
        if not kept_v:
            return tracks
        v_end = (kept_v[-1][2] / v_ts) + kept_v[-1][0]
        keep = lambda dur, start, ts: (start / ts) + (dur * 0.5) <= v_end
    else:
        return tracks

    sliced = {}
    for kind, items in tracks.items():
        sliced_items = []
        for track in items:
            ts = track['timescale']
            segs = [seg for seg in track['segments'] if keep(seg[0], seg[2], ts)]
            if segs:
                tcopy = dict(track)
                tcopy['segments'] = segs
                sliced_items.append(tcopy)
        sliced[kind] = sliced_items
    return sliced


def _render_hls_media(track, is_dynamic, started_dynamic, media_sequence=0, live=False, start_offset=0.0):
    """Render a media playlist (single track or multi-part stitched VOD with discontinuities).

    Start-over grows from the programme start, so it is an EVENT playlist that starts at 00:00.
    Live drops old segments as its window slides, which EVENT forbids, so it gets no type.
    """
    parts = track.get('parts')
    if parts is not None:
        all_durs = [d for part in parts for d, _, _ in part['segments']]
    else:
        all_durs = [d for d, _, _ in track['segments']]
    max_dur = max(all_durs, default=10.0)
    lines = [
        '#EXTM3U',
        '#EXT-X-VERSION:7',
        f'#EXT-X-TARGETDURATION:{max(1, math.ceil(max_dur))}',
        f'#EXT-X-MEDIA-SEQUENCE:{media_sequence}',
    ]
    if not (live and is_dynamic):
        lines.append(f'#EXT-X-PLAYLIST-TYPE:{"EVENT" if started_dynamic else "VOD"}')
        if started_dynamic:
            lines.append('#EXT-X-START:TIME-OFFSET=0.0')
        elif start_offset > 0:
            lines.append(f'#EXT-X-START:TIME-OFFSET={start_offset:.3f},PRECISE=YES')
    if parts is not None:
        for idx, part in enumerate(parts):
            if not part['segments']:
                continue
            if idx > 0:
                lines.append('#EXT-X-DISCONTINUITY')
            if part.get('init'):
                lines.append(f'#EXT-X-MAP:URI="{part["init"]}"')
            for dur, url, _ in part['segments']:
                lines.append(f'#EXTINF:{dur:.6f},')
                lines.append(url)
    else:
        if track.get('init'):
            lines.append(f'#EXT-X-MAP:URI="{track["init"]}"')
        for dur, url, _ in track['segments']:
            lines.append(f'#EXTINF:{dur:.6f},')
            lines.append(url)
    if not is_dynamic:
        lines.append('#EXT-X-ENDLIST')
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _accepts_gzip():
    header = request.headers.get('Accept-Encoding', '')
    if not header:
        return False
    gzip_q = None
    wildcard_q = None
    for item in header.split(','):
        parts = [part.strip() for part in item.split(';')]
        coding = parts[0].lower()
        if coding not in ('gzip', 'x-gzip', '*'):
            continue
        q = 1.0
        valid = True
        for param in parts[1:]:
            if '=' not in param:
                continue
            key, val = (p.strip().lower() for p in param.split('=', 1))
            if key == 'q':
                try:
                    q = float(val)
                except ValueError:
                    valid = False
                    break
                if not math.isfinite(q) or not 0.0 <= q <= 1.0:
                    valid = False
                break
        if not valid:
            continue
        if coding in ('gzip', 'x-gzip'):
            gzip_q = q if gzip_q is None else max(gzip_q, q)
        else:
            wildcard_q = q if wildcard_q is None else max(wildcard_q, q)
    if gzip_q is not None:
        return gzip_q > 0
    return wildcard_q is not None and wildcard_q > 0


def _hls_playlist_response(body, gzipped=None):
    headers = {'Cache-Control': 'no-cache', 'Vary': 'Accept-Encoding'}
    if _accepts_gzip():
        payload = gzipped if gzipped is not None else gzip.compress(body, compresslevel=1)
        headers['Content-Encoding'] = 'gzip'
    else:
        payload = body
    return apply_cors_headers(Response(payload, mimetype='application/vnd.apple.mpegurl', headers=headers))


def _load_hls(sid, url, user_agent, cookies, origins, hls):
    """Fetch the DASH manifest behind an HLS session; returns tracks, is_dynamic, t0, cookies, url."""
    with _CDNSession() as session:
        session.cookies.update(cookies)
        with session.get(url, headers={'User-Agent': user_agent}, timeout=10) as upstream:
            upstream.raise_for_status()
            tracks, is_dynamic, t0 = _parse_hls_tracks(
                upstream.content, upstream.url, f'{hls["public_url"].rstrip("/")}/segproxy/{sid}/', origins, hls['t0'],
            )
            return tracks, is_dynamic, t0, session.cookies.copy(), upstream.url


def proxy_hls_master(stream_info, public_url, channel_id=None):
    prefer_best, error = _parse_quality_arg()
    if error is not None:
        return error
    key = (f'hls:{channel_id}', public_url) if channel_id is not None else None
    with SEGMENT_SESSIONS_LOCK:
        lock = CHANNEL_LOCKS.setdefault(key, threading.Lock()) if key is not None else threading.Lock()
    with lock:
        return _hls_master(stream_info, public_url, key, prefer_best=prefer_best)


def _hls_master(stream_info, public_url, key, prefer_best=False, attempts=RECORDING_ADDRESS_ATTEMPTS):
    now = time.monotonic()
    with SEGMENT_SESSIONS_LOCK:
        sid = CHANNEL_SESSIONS.get(key) if key is not None else None
        cached = SEGMENT_SESSIONS.get(sid) if sid else None
        if cached and (cached['expires'] <= now or 'hls' not in cached):
            cached = None
        if cached:
            cached['expires'] = now + SEGMENT_SESSION_TTL_SECONDS
            if sid in HLS_CACHE:
                return _hls_playlist_response(_render_hls_master(HLS_CACHE[sid]['tracks'], public_url, sid, prefer_best=prefer_best))
            url, user_agent, cookies = cached['manifest_url'], cached['user_agent'], cached['cookies']
            origins, hls = list(cached['origins']), dict(cached['hls'])

    if not cached:
        info = stream_info() if callable(stream_info) else stream_info
        if info.manifest_type != 'mpd':
            return redirect(info.url, code=303)
        url, user_agent, cookies, origins = info.url, info.user_agent, {}, []
        sid = uuid.uuid4().hex
        hls = {'t0': None, 'live': bool(getattr(info, 'live', True)), 'public_url': public_url}

    try:
        tracks, is_dynamic, t0, cookies, manifest_url = _load_hls(sid, url, user_agent, cookies, origins, hls)
    except (requests.RequestException, ET.ParseError, ValueError) as error:
        _record('cdn_errors', error_type=type(error).__name__)
        current_app.logger.warning('HLS DASH fetch failed: %s', type(error).__name__)
        if cached:
            _invalidate_session(sid)
            return _hls_master(stream_info, public_url, key, prefer_best=prefer_best)
        if _needs_another_address(error, stream_info, info, attempts):
            return _hls_master(stream_info, public_url, key, prefer_best=prefer_best, attempts=attempts - 1)
        abort(502)
    hls['t0'] = t0
    hls.setdefault('started_dynamic', is_dynamic)

    now = time.monotonic()
    with SEGMENT_SESSIONS_LOCK:
        _drop_expired_sessions(now)
        SEGMENT_SESSIONS[sid] = {
            'origins': origins, 'cookies': cookies, 'user_agent': user_agent,
            'expires': now + SEGMENT_SESSION_TTL_SECONDS,
            'manifest_url': manifest_url, 'manifest': b'', 'manifest_time': now,
            'live_windows': {}, 'live': hls['live'], 'hls': hls,
        }
        HLS_CACHE[sid] = {'tracks': tracks, 'is_dynamic': is_dynamic, 'time': now,
                          'sequences': _hls_sequences({}, tracks), 'timescales': {}, 'rendered': {}}
        if key is not None:
            CHANNEL_SESSIONS[key] = sid
    if not cached:
        _record('sessions_created')
    _persist_sessions(force=True)
    return _hls_playlist_response(_render_hls_master(tracks, public_url, sid, prefer_best=prefer_best))


def proxy_hls_stitched_master(parts_spec, public_url, channel_id=None):
    """Serve a static HLS VOD playlist stitching optional prev/next programme slices around main."""
    prefer_best, error = _parse_quality_arg()
    if error is not None:
        return error
    key = (f'hls:{channel_id}', public_url) if channel_id is not None else None
    with SEGMENT_SESSIONS_LOCK:
        lock = CHANNEL_LOCKS.setdefault(key, threading.Lock()) if key is not None else threading.Lock()
    with lock:
        return _hls_stitched_master(parts_spec, public_url, key, prefer_best=prefer_best)


def _load_stitched_part(sid, role, factory, info, slice_mode, slice_seconds, public_url):
    # Neighbours are optional, so they may delay the movie by one more request only.
    attempts = RECORDING_ADDRESS_ATTEMPTS if role == 'main' else 2
    while True:
        origins = []
        try:
            tracks, _, t0, cookies, manifest_url = _load_hls(
                sid, info.url, info.user_agent, {}, origins, {'t0': None, 'live': False, 'public_url': public_url},
            )
            break
        except requests.RequestException as error:
            if not _needs_another_address(error, factory, info, attempts):
                raise
        attempts -= 1
        info = factory()
    tracks = _slice_hls_tracks(tracks, slice_mode, slice_seconds)
    if not tracks.get('video') or not tracks['video'][0].get('segments'):
        raise ValueError('No video segments in manifest')
    return {
        'role': role, 'manifest_url': manifest_url, 'user_agent': info.user_agent,
        'cookies': cookies, 'origins': origins, 't0': t0, 'tracks': tracks,
    }


def _hls_stitched_master(parts_spec, public_url, key, prefer_best=False):
    now = time.monotonic()
    with SEGMENT_SESSIONS_LOCK:
        sid = CHANNEL_SESSIONS.get(key) if key is not None else None
        cached = SEGMENT_SESSIONS.get(sid) if sid else None
        if cached and (cached['expires'] <= now or 'hls' not in cached or sid not in HLS_CACHE):
            cached = None
        if cached:
            cached['expires'] = now + SEGMENT_SESSION_TTL_SECONDS
            return _hls_playlist_response(_render_hls_master(HLS_CACHE[sid]['tracks'], public_url, sid, prefer_best=prefer_best))

    sid = uuid.uuid4().hex
    loaded = {}
    # Main goes first: a neighbour that hits Magio's rate limit must not hold up or fail the movie.
    # Then outwards from it, the end of a late movie before the lead-in.
    main_position = next(i for i, spec in enumerate(parts_spec) if spec[0] == 'main')
    broken_roles = set()
    for position, (role, factory, slice_mode, slice_seconds) in sorted(
            enumerate(parts_spec),
            key=lambda item: (('main', 'next', 'prev').index(item[1][0]), abs(item[0] - main_position))):
        if role in broken_roles:
            continue  # A farther programme without the nearer one would leave a hole in the timeline.
        if role == 'main':
            info = factory() if callable(factory) else factory
            if info.manifest_type != 'mpd':
                return redirect(info.url, code=303)
            try:
                main_part = loaded[position] = _load_stitched_part(sid, role, factory, info, slice_mode, slice_seconds, public_url)
            except (requests.RequestException, ET.ParseError, ValueError) as error:
                _record('cdn_errors', error_type=type(error).__name__)
                current_app.logger.warning('Stitched HLS main fetch failed: %s', type(error).__name__)
                abort(502)
            continue
        try:
            info = factory() if callable(factory) else factory
            if info.manifest_type != 'mpd':
                broken_roles.add(role)
                continue
            part = _load_stitched_part(sid, role, factory, info, slice_mode, slice_seconds, public_url)
            if main_part['tracks'].get('audio') and not part['tracks'].get('audio'):
                raise ValueError('No audio segments to match the main programme')
        except Exception as error:  # Neighbours are optional, whatever Magio or the CDN answers.
            current_app.logger.warning('Stitched HLS %s part skipped: %s', role, type(error).__name__)
            broken_roles.add(role)
            continue
        loaded[position] = part

    loaded_parts = [loaded[position] for position in sorted(loaded)]
    all_origins = list(dict.fromkeys(origin for part in loaded_parts for origin in part['origins']))
    start_offset = sum(d for part in loaded_parts if part['role'] == 'prev'
                       for d, _, _ in part['tracks']['video'][0]['segments'])

    stitched_tracks = {'video': [], 'audio': [], 'subtitles': []}
    for kind in ('video', 'audio', 'subtitles'):
        main_items = main_part['tracks'].get(kind, [])
        if kind == 'subtitles' and any(p['role'] == 'prev' and not p['tracks'].get('subtitles') for p in loaded_parts):
            # Omitting pre-roll subtitles would shift the main movie's subtitles earlier by start_offset.
            continue
        for track_idx, main_track in enumerate(main_items):
            parts_list = []
            for p_idx, p_meta in enumerate(loaded_parts):
                p_items = p_meta['tracks'].get(kind, [])
                if not p_items:
                    if kind == 'subtitles':
                        break  # Later parts would move earlier against the video.
                    continue
                if kind in ('audio', 'subtitles') and main_track.get('lang'):
                    # Without the language, use another track: a gap would shift this track against the video.
                    src = next((t for t in p_items if t.get('lang') == main_track['lang']), p_items[0])
                    src_idx = p_items.index(src)
                else:
                    src_idx = track_idx if track_idx < len(p_items) else 0
                    src = p_items[src_idx]
                parts_list.append({
                    'init': f'p{p_idx}/{src_idx}/init.mp4' if src.get('init_url') else None,
                    'segments': [
                        (dur, f'p{p_idx}/{src_idx}/{start}.m4s', start)
                        for dur, _, start in src['segments']
                    ],
                })
            if not parts_list:
                continue
            combined = {
                'bandwidth': main_track['bandwidth'],
                'codecs': main_track['codecs'],
                'width': main_track['width'],
                'height': main_track['height'],
                'lang': main_track['lang'],
                'name': main_track['name'],
                'parts': parts_list,
                'segments': [],
            }
            stitched_tracks[kind].append(combined)

    hls = {'t0': main_part['t0'], 'live': False, 'started_dynamic': False, 'public_url': public_url}
    now = time.monotonic()
    with SEGMENT_SESSIONS_LOCK:
        _drop_expired_sessions(now)
        SEGMENT_SESSIONS[sid] = {
            'origins': all_origins, 'cookies': main_part['cookies'], 'user_agent': main_part['user_agent'],
            'expires': now + SEGMENT_SESSION_TTL_SECONDS,
            'manifest_url': main_part['manifest_url'], 'manifest': b'', 'manifest_time': now,
            'live_windows': {}, 'live': False, 'hls': hls,
        }
        HLS_CACHE[sid] = {
            'tracks': stitched_tracks, 'parts': loaded_parts, 'is_dynamic': False, 'stitched': True,
            'start_offset': start_offset, 'time': now, 'sequences': {}, 'timescales': {}, 'rendered': {},
        }
        if key is not None:
            CHANNEL_SESSIONS[key] = sid
    _record('sessions_created')
    _persist_sessions(force=True)
    return _hls_playlist_response(_render_hls_master(stitched_tracks, public_url, sid, prefer_best=prefer_best))


def _acquire_hls_lock(sid):
    now = time.monotonic()
    with SEGMENT_SESSIONS_LOCK:
        session_info = SEGMENT_SESSIONS.get(sid)
        if session_info is None or 'hls' not in session_info:
            return None, Response(status=404)
        if session_info['expires'] <= now:
            return None, Response(status=410)
        session_info['expires'] = now + SEGMENT_SESSION_TTL_SECONDS
        return CHANNEL_LOCKS.setdefault(('hls_sid', sid), threading.Lock()), None


def _get_hls_entry_locked(sid, refresh_if_stale=False):
    with SEGMENT_SESSIONS_LOCK:
        session_info = SEGMENT_SESSIONS.get(sid)
        if session_info is None or 'hls' not in session_info:
            return None, None, None, Response(status=404)
        hls = dict(session_info['hls'])
        hls_entry = HLS_CACHE.get(sid)
        stale = (hls_entry is None or (
            refresh_if_stale and hls_entry['is_dynamic']
            and not hls_entry.get('stitched')
            and time.monotonic() - hls_entry['time'] >= HLS_REFRESH_SECONDS))
        if stale:
            url, user_agent = session_info['manifest_url'], session_info['user_agent']
            cookies, origins = session_info['cookies'], list(session_info['origins'])
    if stale:
        try:
            tracks, is_dynamic, _, cookies, manifest_url = _load_hls(sid, url, user_agent, cookies, origins, hls)
        except (requests.RequestException, ET.ParseError, ValueError) as error:
            _record('cdn_errors', error_type=type(error).__name__)
            current_app.logger.warning('HLS refresh failed: %s', type(error).__name__)
            if hls_entry is None:
                abort(502)
        else:
            with SEGMENT_SESSIONS_LOCK:
                if sid in SEGMENT_SESSIONS:
                    SEGMENT_SESSIONS[sid].update(origins=origins, cookies=cookies, manifest_url=manifest_url)
                    session_info = SEGMENT_SESSIONS[sid]
                hls_entry = {
                    'tracks': tracks, 'is_dynamic': is_dynamic, 'time': time.monotonic(),
                    'sequences': _hls_sequences((hls_entry or {}).get('sequences', {}), tracks),
                    'timescales': (hls_entry or {}).get('timescales', {}),
                    'rendered': {},
                }
                HLS_CACHE[sid] = hls_entry
    return session_info, hls, hls_entry, None


@dash_proxy.route('/hls/<sid>/<kind>/<int:track_idx>.m3u8', methods=['GET', 'HEAD', 'OPTIONS'])
def hls_media_playlist(sid, kind, track_idx):
    if request.method == 'OPTIONS':
        return Response(status=204)
    if kind not in ('video', 'audio', 'subtitles'):
        return Response(status=404)

    lock, error_resp = _acquire_hls_lock(sid)
    if error_resp is not None:
        return error_resp

    with lock:
        _, hls, hls_entry, error_resp = _get_hls_entry_locked(sid, refresh_if_stale=True)
        if error_resp is not None:
            return error_resp
        tracks_list = hls_entry['tracks'].get(kind, [])
        if track_idx < 0 or track_idx >= len(tracks_list):
            return Response(status=404)
        rendered_cache = hls_entry.setdefault('rendered', {})
        cache_key = (kind, track_idx)
        entry_bytes = rendered_cache.get(cache_key)
        if entry_bytes is None:
            media_sequence = hls_entry['sequences'].get(cache_key, (0,))[0]
            body = _render_hls_media(tracks_list[track_idx], hls_entry['is_dynamic'], hls['started_dynamic'],
                                     media_sequence, hls['live'], hls_entry.get('start_offset', 0.0))
            entry_bytes = {'raw': body, 'gzip': None}
            rendered_cache[cache_key] = entry_bytes
        if _accepts_gzip():
            if entry_bytes['gzip'] is None:
                entry_bytes['gzip'] = gzip.compress(entry_bytes['raw'], compresslevel=1)
            return _hls_playlist_response(entry_bytes['raw'], entry_bytes['gzip'])
        return _hls_playlist_response(entry_bytes['raw'])


@dash_proxy.route('/hls/<sid>/<kind>/<int:track_idx>/init.mp4', methods=['GET', 'HEAD', 'OPTIONS'])
@dash_proxy.route('/hls/<sid>/<kind>/<int:track_idx>/<int:start>.m4s', methods=['GET', 'HEAD', 'OPTIONS'])
def hls_segment(sid, kind, track_idx, start=None):
    if request.method == 'OPTIONS':
        return Response(status=204)
    if kind not in ('video', 'audio', 'subtitles'):
        return Response(status=404)

    lock, error_resp = _acquire_hls_lock(sid)
    if error_resp is not None:
        return error_resp

    # A playlist refresh holds the session lock while it waits for the CDN, so segments use the
    # cached tracks without it. Only a cold cache (after a restart) has to load the manifest.
    with SEGMENT_SESSIONS_LOCK:
        session_info = SEGMENT_SESSIONS.get(sid)
        hls_entry = HLS_CACHE.get(sid)
    if session_info is None or hls_entry is None:
        with lock:
            session_info, _, hls_entry, error_resp = _get_hls_entry_locked(sid, refresh_if_stale=False)
        if error_resp is not None:
            return error_resp

    tracks_list = hls_entry['tracks'].get(kind, [])
    if track_idx < 0 or track_idx >= len(tracks_list):
        return Response(status=404)
    track = tracks_list[track_idx]
    if start is None:
        if not track.get('init_url'):
            return Response(status=404)
        target_url = track['init_url']
        hls_init = True
        hls_t0 = None
    else:
        target_url = track['media_url_template'].replace('$Time$', str(start))
        hls_init = False
        t0 = session_info['hls'].get('t0') if (kind != 'subtitles' or track.get('init_url')) else None
        hls_t0 = Decimal(repr(t0)) if t0 else None
    hls_timescale = track['timescale']

    return _proxy_upstream_segment(
        sid, session_info, target_url,
        hls_kind=kind, hls_init=hls_init, hls_t0=hls_t0, hls_timescale=hls_timescale,
    )


@dash_proxy.route('/hls/<sid>/<kind>/p<int:part_idx>/<int:track_idx>/init.mp4', methods=['GET', 'HEAD', 'OPTIONS'])
@dash_proxy.route('/hls/<sid>/<kind>/p<int:part_idx>/<int:track_idx>/<int:start>.m4s', methods=['GET', 'HEAD', 'OPTIONS'])
def hls_stitched_segment(sid, kind, part_idx, track_idx, start=None):
    if request.method == 'OPTIONS':
        return Response(status=204)
    if kind not in ('video', 'audio', 'subtitles'):
        return Response(status=404)

    lock, error_resp = _acquire_hls_lock(sid)
    if error_resp is not None:
        return error_resp

    with SEGMENT_SESSIONS_LOCK:
        session_info = SEGMENT_SESSIONS.get(sid)
        hls_entry = HLS_CACHE.get(sid)
    if session_info is None or hls_entry is None or 'parts' not in hls_entry:
        return Response(status=410)
    parts = hls_entry['parts']
    if part_idx < 0 or part_idx >= len(parts):
        return Response(status=404)
    part_meta = parts[part_idx]
    tracks_list = part_meta['tracks'].get(kind, [])
    if track_idx < 0 or track_idx >= len(tracks_list):
        return Response(status=404)
    track = tracks_list[track_idx]
    if start is None:
        if not track.get('init_url'):
            return Response(status=404)
        target_url = track['init_url']
        hls_init = True
        hls_t0 = None
    else:
        target_url = track['media_url_template'].replace('$Time$', str(start))
        hls_init = False
        t0 = part_meta.get('t0') if (kind != 'subtitles' or track.get('init_url')) else None
        hls_t0 = Decimal(repr(t0)) if t0 else None
    part_session = {
        'user_agent': part_meta['user_agent'],
        'cookies': part_meta['cookies'],
        'origins': part_meta['origins'],
    }
    return _proxy_upstream_segment(
        sid, part_session, target_url,
        hls_kind=f'p{part_idx}:{kind}:{track_idx}', hls_init=hls_init,
        hls_t0=hls_t0, hls_timescale=track['timescale'],
    )
