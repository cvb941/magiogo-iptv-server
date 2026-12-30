"""Advertisement break lookup for HLS sessions from Magio's public ad-skipping CDN.

Ad positions are returned in player time (seconds from the start of the HLS session timeline),
so a client can seek straight over a break without touching Magio's playback restrictions.
"""

import datetime as dt
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path

import requests
from flask import Blueprint, Response, current_app, jsonify, request

import dash_proxy
from dash_proxy import apply_cors_headers
from magiogo import UA


LOGGER = logging.getLogger(__name__)
DEFAULT_ADS_CDN_URL = 'https://ads-sk.cdn.magio.tv/schedules/ads'
VALID_SCHEDULE_ID = re.compile(r'^\d{1,32}$')
STALE_FALLBACK_MAX_AGE = 24 * 3600
DISK_CACHE_MAX_AGE = 14 * 86400
PROGRAMME_MIN_DURATION_FOR_ADS = 60
CACHE_DIR_NAME = 'ad-breaks-v2'
MIN_UNCERTAIN_DURATION = 30.0
# Checked against the video: 7 of 10 blocks of 3-3.5 min were real breaks, none of the 8 longer than 4 min.
MAX_UNCERTAIN_DURATION = 240.0

# Magio's ad CDN publishes UTC times that are not aligned with the media timeline of every broadcaster.
# Measured against the video of archive streams (age-rating bug, channel idents, first/last ad frame):
# {media house: (shift of the break start, shift of the break end)} in seconds. Values were picked
# conservatively: some of the break may stay, but its skip should not cut into the programme.
# Override with MAGIO_AD_BREAK_OFFSETS='{"JOJ": [-14, 144]}'. Unknown broadcasters are left as published.
DEFAULT_AD_BREAK_OFFSETS = {
    'CME': (8.0, 8.0),    # Markiza, Doma, Dajto: CDN times are ~8 s ahead of the video, same duration
    # JOJ, JOJ Plus, JOJ KRIMI: the start is exact. Trailing promos last 60-190 s, shortest before a film's start.
    'JOJ': (0.0, 45.0),
}
MAX_AD_BREAK_OFFSET = 900.0

ad_breaks = Blueprint('ad_breaks', __name__)
ad_breaks.after_request(apply_cors_headers)


def _enabled():
    return os.environ.get('MAGIO_AD_BREAKS', '1').strip().lower() not in ('0', 'false', 'no', 'off')


def _ads_cdn_url():
    return os.environ.get('MAGIO_ADS_CDN_URL', DEFAULT_ADS_CDN_URL)


def _parse_iso_epoch(value):
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def parse_ad_blocks(payload):
    """Extract sorted (start, end, skip) epoch blocks exactly as published by a schedules/ads response."""
    if not isinstance(payload, dict):
        return [], None
    policy = payload.get('adSkipPolicy') if isinstance(payload.get('adSkipPolicy'), str) else None
    blocks = []
    for item in payload.get('adBlocks') or []:
        if not isinstance(item, dict):
            continue
        start = _parse_iso_epoch(item.get('adStartTimeUTC'))
        end = _parse_iso_epoch(item.get('adEndTimeUTC'))
        skip = _parse_iso_epoch(item.get('adSkipTimeUTC'))
        if start is None or end is None or end - start < 1.0:
            continue
        if skip is None:
            # Blocks without a skip time may be real breaks or planned ones that never aired,
            # so flag the plausible ones as uncertain.
            if not (MIN_UNCERTAIN_DURATION <= end - start <= MAX_UNCERTAIN_DURATION):
                continue
            blocks.append({'start': start, 'end': end, 'skip': end, 'uncertain': True})
            continue
        skip = max(start, min(end, skip))
        blocks.append({'start': start, 'end': end, 'skip': skip})
    blocks.sort(key=lambda b: (b['start'], b['end']))
    return blocks, policy


def parse_media_house(payload):
    house = payload.get('mediaHouse') if isinstance(payload, dict) else None
    return house.strip().upper() if isinstance(house, str) and house.strip() else None


def ad_break_offsets():
    """{MEDIA HOUSE: (start shift, end shift)}: measured defaults, optionally overridden from the environment."""
    offsets = dict(DEFAULT_AD_BREAK_OFFSETS)
    configured = os.environ.get('MAGIO_AD_BREAK_OFFSETS', '').strip()
    if not configured:
        return offsets
    try:
        parsed = json.loads(configured)
    except ValueError:
        LOGGER.warning('MAGIO_AD_BREAK_OFFSETS is not valid JSON; ignoring it')
        return offsets
    if not isinstance(parsed, dict):
        LOGGER.warning('MAGIO_AD_BREAK_OFFSETS must be a JSON object; ignoring it')
        return offsets
    for name, pair in parsed.items():
        try:
            lead, tail = float(pair[0]), float(pair[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if all(math.isfinite(value) and abs(value) <= MAX_AD_BREAK_OFFSET for value in (lead, tail)):
            offsets[str(name).strip().upper()] = (lead, tail)
    return offsets


def calibrate_blocks(blocks, media_house):
    """Align published ad blocks with the video of the given broadcaster."""
    lead, tail = ad_break_offsets().get(media_house or '', (0.0, 0.0))
    calibrated = []
    for block in blocks or []:
        start = block['start'] + lead
        end = block['end'] + tail
        if end - start < 1.0:
            continue
        skip = max(start, min(end, block.get('skip', block['end']) + lead))
        entry = {'start': start, 'end': end, 'skip': skip}
        if block.get('uncertain'):
            entry['uncertain'] = True
        calibrated.append(entry)
    calibrated.sort(key=lambda b: (b['start'], b['end']))
    return calibrated


def merge_player_intervals(intervals):
    # An uncertain block must neither become confirmed by touching a real break nor cast doubt on it.
    merged = [entry for uncertain in (False, True)
              for entry in _merge_intervals([i for i in intervals if bool(i.get('uncertain')) == uncertain])]
    return sorted(merged, key=lambda m: (m['start'], m['end']))


def _merge_intervals(intervals):
    merged = []
    for item in sorted(intervals, key=lambda x: (x['start'], x['end'])):
        if item['end'] - item['start'] < 0.5 or item['end'] <= 0:
            continue
        start = max(0.0, round(item['start'], 3))
        end = max(start, round(item['end'], 3))
        skip = max(start, min(end, round(item.get('skip', item.get('skipAfter', item['end'])), 3)))
        if merged and start <= merged[-1]['end'] + 0.5:
            prev = merged[-1]
            prev['end'] = max(prev['end'], end)
            prev['skipAfter'] = min(prev['skipAfter'], skip)
        else:
            entry = {'start': start, 'end': end, 'skipAfter': skip}
            if item.get('uncertain'):
                entry['uncertain'] = True
            merged.append(entry)
    return [m for m in merged if m['end'] - m['start'] >= 0.5]


def part_layout(hls_entry):
    """Build (player_offset, first_epoch, duration) per stitched part from loaded segments."""
    layout = []
    offset = 0.0
    for part in hls_entry.get('parts') or []:
        video_tracks = (part.get('tracks') or {}).get('video') or []
        if not video_tracks or not video_tracks[0].get('segments'):
            continue
        track = video_tracks[0]
        timescale = track.get('timescale') or 1
        segments = track['segments']
        duration = sum(d for d, _, _ in segments)
        first_epoch = segments[0][2] / timescale if timescale else part.get('t0')
        if first_epoch is None:
            continue
        layout.append((offset, float(first_epoch), float(duration)))
        offset += float(duration)
    return layout


def map_blocks_to_player(blocks, t0=None, parts=None):
    """Map wall-clock UTC ad blocks onto HLS player positions."""
    intervals = []
    if parts is not None:
        for block in blocks:
            pieces = []
            for offset, first_epoch, duration in parts:
                last_epoch = first_epoch + duration
                s_epoch = max(block['start'], first_epoch)
                e_epoch = min(block['end'], last_epoch)
                if e_epoch <= s_epoch:
                    continue
                s = offset + (s_epoch - first_epoch)
                e = offset + (e_epoch - first_epoch)
                sk_epoch = max(s_epoch, min(e_epoch, block.get('skip', block['end'])))
                sk = offset + (sk_epoch - first_epoch)
                piece = {'start': s, 'end': e, 'skip': sk}
                if block.get('uncertain'):
                    piece['uncertain'] = True
                pieces.append(piece)
            intervals.extend(merge_player_intervals(pieces))
        return merge_player_intervals(intervals)

    if not t0 or not math.isfinite(t0) or t0 < 86400:
        return []
    for block in blocks:
        interval = {
            'start': block['start'] - t0,
            'end': block['end'] - t0,
            'skip': block.get('skip', block['end']) - t0,
        }
        if block.get('uncertain'):
            interval['uncertain'] = True
        intervals.append(interval)
    return merge_player_intervals(intervals)


class AdBreaksService:
    """Cached client for schedules/ads and HLS session context resolver."""

    def __init__(self, storage_dir='storage', xtream=None, session=None):
        self.cache_dir = Path(storage_dir) / CACHE_DIR_NAME
        self.xtream = xtream
        self.session = session or requests.Session()
        self.lock = threading.Lock()
        self.mem = {}
        self.key_locks = {}
        self._prune_counter = 0

    def _disk_path(self, schedule_id):
        return self.cache_dir / f'{schedule_id}.json'

    def _read_disk(self, schedule_id):
        try:
            saved = json.loads(self._disk_path(schedule_id).read_text(encoding='utf-8'))
            if not isinstance(saved, dict) or not isinstance(saved.get('data'), dict):
                return None
            if not isinstance(saved.get('at'), (int, float)):
                return None
            return saved
        except (OSError, ValueError, TypeError):
            return None

    def _write_disk(self, schedule_id, entry):
        path = self._disk_path(schedule_id)
        temporary = None
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as out:
                temporary = out.name
                json.dump({'at': entry['at'], 'ttl': entry['ttl'], 'data': entry['data']}, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
            temporary = None
        except OSError as error:
            LOGGER.debug('Ad-break disk cache write failed: %s', type(error).__name__)
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

        self._prune_counter += 1
        if self._prune_counter % 50 == 0:
            self._prune_disk()

    def _prune_disk(self):
        cutoff = time.time() - DISK_CACHE_MAX_AGE
        try:
            for path in self.cache_dir.glob('*.json'):
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    @staticmethod
    def _present(data, stale):
        # The cache keeps what Magio published; calibration is applied on every read so it can be tuned later.
        return dict(data, blocks=calibrate_blocks(data.get('blocks'), data.get('mediaHouse')), stale=stale)

    def _key_lock(self, schedule_id):
        with self.lock:
            return self.key_locks.setdefault(schedule_id, threading.Lock())

    def _programme_end(self, channel_id, schedule_id):
        if not channel_id or self.xtream is None or not hasattr(self.xtream, '_cached_epg'):
            return None
        try:
            cached = self.xtream._cached_epg(str(channel_id)) or {}
        except Exception:
            return None
        for row in cached.get('programmes') or []:
            if str(row.get('schedule_id') or '') == str(schedule_id):
                end = row.get('end')
                return float(end) if isinstance(end, (int, float)) else None
        return None

    def _ttl_for(self, policy, programme_end):
        now = time.time()
        if policy in ('NO_ADS', 'NOT_FOUND'):
            return 3600.0
        if programme_end is not None and now > programme_end + 300:
            return 6 * 3600.0
        if programme_end is not None and now < programme_end - 120:
            return 45.0
        return 180.0

    def get_schedule(self, schedule_id, channel_id=None):
        """Return {'policy': str|None, 'blocks': [...], 'stale': bool} or None on failure without stale data."""
        schedule_id = str(schedule_id or '').strip()
        if not VALID_SCHEDULE_ID.match(schedule_id):
            return None
        now = time.time()
        with self.lock:
            cached = self.mem.get(schedule_id)
        if cached and now - cached['at'] < cached['ttl']:
            return self._present(cached['data'], False)

        disk = self._read_disk(schedule_id)
        if disk and now - disk['at'] < disk.get('ttl', 60):
            with self.lock:
                self.mem[schedule_id] = disk
            return self._present(disk['data'], False)

        with self._key_lock(schedule_id):
            now = time.time()
            with self.lock:
                cached = self.mem.get(schedule_id)
            if cached and now - cached['at'] < cached['ttl']:
                return self._present(cached['data'], False)

            programme_end = self._programme_end(channel_id, schedule_id)
            try:
                response = self.session.get(
                    _ads_cdn_url(),
                    params={'service': 'ARCHIVE', 'scheduleId': schedule_id},
                    headers={'User-Agent': UA, 'Origin': 'https://www.magiogo.sk', 'Referer': 'https://www.magiogo.sk/'},
                    timeout=(4, 10),
                )
            except requests.RequestException as error:
                LOGGER.debug('Ad-break fetch failed for %s: %s', schedule_id, type(error).__name__)
                response = None

            data = None
            ttl = 45.0
            if response is not None:
                if response.status_code == 417:
                    data = {'policy': 'NO_ADS', 'blocks': []}
                    ttl = self._ttl_for('NO_ADS', programme_end)
                elif response.status_code == 400:
                    data = {'policy': 'NOT_FOUND', 'blocks': []}
                    ttl = self._ttl_for('NOT_FOUND', programme_end)
                elif response.status_code == 200:
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                    if isinstance(payload, dict) and (payload.get('adBlocks') is not None or payload.get('success') is True):
                        blocks, policy = parse_ad_blocks(payload)
                        data = {'policy': policy or 'NOT_SKIPPABLE', 'blocks': blocks, 'mediaHouse': parse_media_house(payload)}
                        ttl = self._ttl_for(data['policy'], programme_end)

            if data is not None:
                entry = {'at': time.time(), 'ttl': ttl, 'data': data}
                with self.lock:
                    self.mem[schedule_id] = entry
                    if len(self.mem) > 1024:
                        oldest = sorted(self.mem, key=lambda k: self.mem[k]['at'])[:256]
                        for key in oldest:
                            self.mem.pop(key, None)
                self._write_disk(schedule_id, entry)
                return self._present(data, False)

            # Fail open on transient upstream errors: reuse recent stale cache when available.
            stale_data = None
            if cached and now - cached['at'] < STALE_FALLBACK_MAX_AGE:
                stale_data = cached['data']
            elif disk and now - disk['at'] < STALE_FALLBACK_MAX_AGE:
                stale_data = disk['data']
            if stale_data is not None:
                stale_entry = {'at': time.time(), 'ttl': 30.0, 'data': stale_data}
                with self.lock:
                    self.mem[schedule_id] = stale_entry
                return self._present(stale_data, True)
            return None

    def _find_channel_key(self, sid):
        best = None
        with dash_proxy.SEGMENT_SESSIONS_LOCK:
            keys = [key for key, value in dash_proxy.CHANNEL_SESSIONS.items() if value == sid]
        for key in keys:
            if not isinstance(key, tuple) or not key or not isinstance(key[0], str):
                continue
            name = key[0]
            if not name.startswith('hls:'):
                continue
            rest = name[4:]
            rank = 0 if ':' in rest else 1
            if best is None or rank < best[0]:
                best = (rank, rest)
        return best[1] if best else None

    def _current_programme_from_epg(self, channel_id, now=None):
        now = now or time.time()
        if not channel_id or self.xtream is None or not hasattr(self.xtream, '_cached_epg'):
            return None
        try:
            cached = self.xtream._cached_epg(str(channel_id)) or {}
        except Exception:
            return None
        rows = cached.get('programmes') or []
        for row in rows:
            if isinstance(row.get('start'), (int, float)) and isinstance(row.get('end'), (int, float)):
                if row['start'] <= now < row['end']:
                    return row
        return None

    def session_adbreaks(self, sid):
        with dash_proxy.SEGMENT_SESSIONS_LOCK:
            session_info = dash_proxy.SEGMENT_SESSIONS.get(sid)
            hls_entry = dash_proxy.HLS_CACHE.get(sid)
            if session_info is None or 'hls' not in session_info:
                return None
            if session_info['expires'] + dash_proxy.STALE_SESSION_RETENTION_SECONDS <= time.monotonic():
                return None
            hls = dict(session_info['hls'])
            is_stitched = bool(hls_entry and hls_entry.get('stitched'))
            layout = part_layout(hls_entry) if (hls_entry and is_stitched) else None

        rest = self._find_channel_key(sid)
        kind = 'live'
        channel_id = None
        schedule_id = None
        if rest is not None:
            if ':' in rest:
                parts = rest.split(':', 2)
                if len(parts) == 3 and parts[0] in ('archive', 'startover', 'archive-vod'):
                    kind = parts[0]
                    channel_id, schedule_id = parts[1], parts[2]
            if schedule_id is None and rest:
                channel_id = rest
                kind = 'live'
        if kind == 'archive-vod':
            is_stitched = True
            if layout is None and hls_entry is not None:
                layout = part_layout(hls_entry)

        programme_end = None
        if schedule_id:
            programme_end = self._programme_end(channel_id, schedule_id)
        else:
            t0 = hls.get('t0')
            probe_time = time.time() if not t0 else max(time.time() - 45, t0)
            current = self._current_programme_from_epg(channel_id, now=probe_time)
            if current is None and t0:
                # For live edge t0 is the sliding window start, so look at wall-clock now.
                current = self._current_programme_from_epg(channel_id, now=time.time())
            if current and current.get('schedule_id'):
                schedule_id = str(current['schedule_id'])
                end = current.get('end')
                programme_end = float(end) if isinstance(end, (int, float)) else None

        t0 = hls.get('t0')
        breaks = []
        policy = None
        media_house = None
        stale = False
        if schedule_id:
            schedule = self.get_schedule(schedule_id, channel_id=channel_id)
            if schedule is not None:
                policy = schedule.get('policy')
                media_house = schedule.get('mediaHouse')
                stale = bool(schedule.get('stale'))
                if policy not in ('NO_ADS', 'NOT_FOUND'):
                    breaks = map_blocks_to_player(
                        schedule.get('blocks') or [],
                        t0=None if is_stitched else t0,
                        parts=layout if is_stitched else None,
                    )
                    if is_stitched and layout is None:
                        breaks = []

        return {
            'enabled': True,
            'kind': kind,
            'channelId': str(channel_id) if channel_id is not None else None,
            'scheduleId': str(schedule_id) if schedule_id is not None else None,
            'policy': policy,
            'mediaHouse': media_house,
            't0': t0,
            'programmeEnd': programme_end,
            'stale': stale,
            'adBreaks': breaks,
        }


def init_ad_breaks(app, xtream=None, storage_dir='storage'):
    service = AdBreaksService(storage_dir=storage_dir, xtream=xtream)
    app.extensions['ad_breaks'] = service
    if 'ad_breaks' not in app.blueprints:
        app.register_blueprint(ad_breaks)
    return service


@ad_breaks.route('/hls/<sid>/adbreaks', methods=['GET', 'HEAD', 'OPTIONS'])
def hls_adbreaks(sid):
    if request.method == 'OPTIONS':
        return Response(status=204)
    if not _enabled():
        return jsonify({'enabled': False, 'adBreaks': []})
    service = current_app.extensions.get('ad_breaks')
    if service is None:
        return jsonify({'enabled': False, 'adBreaks': []})
    result = service.session_adbreaks(sid)
    if result is None:
        response = jsonify({'enabled': _enabled(), 'adBreaks': [], 'error': 'session_not_found'})
        response.status_code = 404
    else:
        response = jsonify(result)
    response.headers['Cache-Control'] = 'no-cache'
    return response
