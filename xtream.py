import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import os
import tempfile
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import requests
from flask import Blueprint, Response, current_app, request, send_file
from werkzeug.exceptions import HTTPException, NotFound

from client import IPTVException
from dash_proxy import proxy_hls_master, proxy_hls_stitched_master, proxy_manifest
from magiogo import ApiCooldownError, MagioGoException


UNCATEGORIZED = ('0', 'Magio GO')  # channels in no Magio category (or categories unavailable)


def _archive_vod_enabled():
    return os.environ.get('MAGIO_XTREAM_ARCHIVE_VOD', '1').strip().lower() not in ('0', 'false', 'no', 'off')


def _env_nonneg_int(name, default):
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def _archive_vod_min_minutes():
    return _env_nonneg_int('MAGIO_XTREAM_ARCHIVE_VOD_MIN_MINUTES', 8)


def _archive_series_enabled():
    return os.environ.get('MAGIO_XTREAM_ARCHIVE_SERIES', '1').strip().lower() not in ('0', 'false', 'no', 'off')


def _archive_series_min_minutes():
    return _env_nonneg_int('MAGIO_XTREAM_ARCHIVE_SERIES_MIN_MINUTES', 5)


def _archive_vod_preroll_seconds():
    return _env_nonneg_int('MAGIO_XTREAM_ARCHIVE_VOD_PREROLL_SECONDS', 300)


def _archive_vod_postroll_seconds():
    return _env_nonneg_int('MAGIO_XTREAM_ARCHIVE_VOD_POSTROLL_SECONDS', 900)


def _roll_parts_spec(role, items, single_sid, target_seconds, magio):
    if target_seconds <= 0:
        return []
    if not items:
        if not single_sid:
            return []
        items = [(single_sid, target_seconds)]
    remaining = target_seconds
    parts = []
    if role == 'prev':
        for sid, dur in reversed(items):
            if dur < remaining:
                parts.append(('prev', lambda s=sid: magio.programme_stream_info(s), 'full', 0))
                remaining -= dur
            else:
                parts.append(('prev', lambda s=sid: magio.programme_stream_info(s), 'tail', remaining))
                break
        parts.reverse()
    else:
        for sid, dur in items:
            if dur < remaining:
                parts.append(('next', lambda s=sid: magio.programme_stream_info(s), 'full', 0))
                remaining -= dur
            else:
                parts.append(('next', lambda s=sid: magio.programme_stream_info(s), 'head', remaining))
                break
    return parts


def _offpeak_score(start_dt):
    hour = start_dt.hour
    if hour >= 22 or hour < 6:
        return 2
    if 6 <= hour < 16:
        return 1
    return 0


def _stable_int_id(key, used_ids):
    val = (zlib.crc32(key.encode('utf-8')) & 0x7FFFFFFF) or 1
    while val in used_ids:
        val = (val % 0x7FFFFFFF) + 1
    used_ids.add(val)
    return val


def _stable_vod_id(title, year, used_ids):
    # Identify the movie, not the airing: a repeat may replace the airing while clients keep the ID.
    return _stable_int_id(f'{title}:{year}', used_ids)


def _format_duration(seconds):
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f'{hours:02d}:{minutes:02d}:{secs:02d}'


class Xtream:
    def __init__(self, magio, storage_dir, context):
        self.magio = magio
        self.path = Path(storage_dir) / 'xtream.json'
        # One file per channel: a refresh rewrites only its own channel's programmes, not every channel's.
        self.epg_dir = Path(storage_dir) / 'xtream-epg'
        self.context = hashlib.sha256(json.dumps(context).encode()).hexdigest()
        self.lock = threading.RLock()
        self.channel_lock = threading.Lock()
        self.epg_locks = {}
        self._vod_cache = {'at': 0.0, 'items': [], 'by_id': {}}
        self._vod_lock = threading.Lock()
        self._series_cache = {'at': 0.0, 'series': [], 'by_id': {}, 'episodes_by_id': {}}
        self._series_lock = threading.Lock()
        self.data = {'context': self.context, 'channels': [], 'updated': 0, 'epg': {}}
        try:
            saved = json.loads(self.path.read_text(encoding='utf-8'))
            if saved.get('context') == self.context and isinstance(saved.get('channels'), list):
                # Programmes saved inside this file by older versions are dropped and fetched again.
                self.data = dict(saved, epg={})
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    @property
    def enabled(self):
        return bool(os.environ.get('XTREAM_USERNAME') and os.environ.get('XTREAM_PASSWORD'))

    def save(self):
        with self.lock:
            text = json.dumps({key: value for key, value in self.data.items() if key != 'epg'})
        self._write(self.path, text)

    def _epg_path(self, key):
        return self.epg_dir / (quote(key, safe='') + '.json')

    def _cached_epg(self, key):
        with self.lock:
            cached = self.data['epg'].get(key)
        if cached is None:
            try:
                saved = json.loads(self._epg_path(key).read_text(encoding='utf-8'))
                if saved.get('context') != self.context or not isinstance(saved.get('programmes'), list):
                    raise ValueError
                cached = {k: saved[k] for k in ('at', 'retry_at', 'programmes') if k in saved}
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                return {}
            with self.lock:
                cached = self.data['epg'].setdefault(key, cached)
        return cached

    def _write(self, path, text):
        temporary = None
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
                temporary = file.name
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        except OSError as error:
            self.magio.diagnostics.record('cache_errors', error_type=type(error).__name__)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def update_channels(self, channels):
        if not self.enabled:
            return
        with self.lock:
            self.data['channels'] = [dict(id=str(c.id), name=c.name, logo=c.logo, archive_days=c.archive_days,
                                          category_id=c.category_id or UNCATEGORIZED[0],
                                          category=c.category or UNCATEGORIZED[1]) for c in channels]
            self.data['updated'] = time.time()
            self.save()

    def channels(self):
        with self.channel_lock:
            stale = time.time() - self.data.get('updated', 0) > 12 * 3600
            # a cache from before channel categories is refreshed once
            if not self.data['channels'] or stale or 'category_id' not in self.data['channels'][0]:
                self.update_channels(self.magio.channels(max_wait=5))
            return list(self.data['channels'])

    def categories(self):
        """[(id, name)] of the channels' categories, in the order of the channel list (Magio's own genre order)."""
        return list(dict.fromkeys((c.get('category_id') or UNCATEGORIZED[0], c.get('category') or UNCATEGORIZED[1])
                                  for c in self.channels()))

    def vod_movies(self):
        if not _archive_vod_enabled():
            return []
        with self._vod_lock:
            if self._vod_cache['at'] > 0 and time.time() - self._vod_cache['at'] < 300:
                return list(self._vod_cache['items'])
            channels = self.channels()
            ch_map = {c['id']: c for c in channels if c['archive_days'] > 0}
            ch_days = {cid: c['archive_days'] for cid, c in ch_map.items()}
            min_secs = _archive_vod_min_minutes() * 60
            raw = self.magio.archive_movies(ch_days, min_duration_seconds=min_secs) if ch_days else []
            best_by_title = {}
            for p in raw:
                cid = p.metadata.get('channel_id', '')
                channel = ch_map.get(cid)
                schedule_id = p.metadata.get('schedule_id')
                if channel is None or not schedule_id:
                    continue
                year = str(p.year) if p.year is not None else ''
                dedup_key = (p.title.strip().lower(), year)
                end_ts = p.end_time.replace(tzinfo=dt.UTC).timestamp()
                rank = (_offpeak_score(p.start_time), end_ts)
                prev = best_by_title.get(dedup_key)
                if prev is None or rank > prev[0]:
                    best_by_title[dedup_key] = (rank, p, channel)

            selected = sorted(best_by_title.values(), key=lambda x: x[1].end_time, reverse=True)
            items, by_id, used_ids = [], {}, set()
            for _, p, channel in selected:
                cid = p.metadata.get('channel_id', '')
                schedule_id = str(p.metadata['schedule_id'])
                year = str(p.year) if p.year is not None else ''
                start_ts = p.start_time.replace(tzinfo=dt.UTC).timestamp()
                end_ts = p.end_time.replace(tzinfo=dt.UTC).timestamp()
                stream_id = _stable_vod_id(p.title.strip().lower(), year, used_ids)
                entry = {
                    'stream_id': stream_id,
                    'schedule_id': schedule_id,
                    'prev_schedule_id': p.metadata.get('prev_schedule_id'),
                    'next_schedule_id': p.metadata.get('next_schedule_id'),
                    'prev_schedule_ids': list(p.metadata.get('prev_schedule_ids') or []),
                    'next_schedule_ids': list(p.metadata.get('next_schedule_ids') or []),
                    'channel_id': cid,
                    'channel_name': channel['name'],
                    'archive_days': channel['archive_days'],
                    'title': p.title,
                    'name': f'{p.title} ({year})' if year else p.title,
                    'original_title': p.metadata.get('original_title', ''),
                    'year': year,
                    'description': p.description or '',
                    'poster': p.poster or '',
                    'thumbnail': p.thumbnail or '',
                    'directors': list(p.directors or []),
                    'actors': list(p.actors or []),
                    'genres': list(p.genres or []),
                    'start': start_ts,
                    'end': end_ts,
                    'duration_secs': max(0, int(end_ts - start_ts)),
                }
                items.append(entry)
                by_id[stream_id] = entry
            self._vod_cache = {'at': time.time(), 'items': items, 'by_id': by_id}
            return list(items)

    def vod_categories(self):
        movies = self.vod_movies()
        if not movies:
            return []
        present = {m['channel_id'] for m in movies}
        return [(c['id'], c['name']) for c in self.channels() if c['id'] in present]

    def vod_movie(self, vod_id):
        if not _archive_vod_enabled():
            return None
        try:
            key = int(vod_id)
        except (TypeError, ValueError):
            return None
        with self._vod_lock:
            cache_valid = self._vod_cache['at'] > 0 and time.time() - self._vod_cache['at'] < 300
            movie = self._vod_cache['by_id'].get(key) if cache_valid else None
        if movie is None and not cache_valid:
            self.vod_movies()
            with self._vod_lock:
                movie = self._vod_cache['by_id'].get(key)
        if movie is None:
            return None
        now = time.time()
        if not (now - movie['archive_days'] * 86400 < movie['start'] < movie['end'] <= now):
            return None
        return movie

    def _refresh_series_cache(self):
        channels = self.channels()
        ch_map = {c['id']: c for c in channels if c['archive_days'] > 0}
        ch_days = {cid: c['archive_days'] for cid, c in ch_map.items()}
        min_secs = _archive_series_min_minutes() * 60
        raw = self.magio.archive_series(ch_days, min_duration_seconds=min_secs) if ch_days else []

        best_by_ep = {}
        for p in raw:
            cid = p.metadata.get('channel_id', '')
            channel = ch_map.get(cid)
            schedule_id = p.metadata.get('schedule_id')
            if channel is None or not schedule_id or p.episodeNo is None:
                continue
            series_name = (p.metadata.get('series_name') or p.title or '').strip()
            if not series_name:
                continue
            season_num = p.seasonNo if (p.seasonNo is not None and p.seasonNo >= 0) else 1
            episode_num = int(p.episodeNo)
            # Without a season, episodes of different seasons share numbers; only the title tells them apart.
            ep_name = (p.metadata.get('episode_title') or '').strip().lower() if p.seasonNo is None else ''
            dedup_key = (series_name.lower(), season_num, episode_num, ep_name)
            end_ts = p.end_time.replace(tzinfo=dt.UTC).timestamp()
            rank = (_offpeak_score(p.start_time), end_ts)
            prev = best_by_ep.get(dedup_key)
            if prev is None or rank > prev[0]:
                best_by_ep[dedup_key] = (rank, p, channel, series_name, season_num, episode_num, ep_name)

        grouped = {}
        for _, *row in best_by_ep.values():
            grouped.setdefault(row[2].lower(), []).append(row)

        series_list = []
        by_id = {}
        episodes_by_id = {}
        used_series_ids = set()
        used_ep_ids = set()

        ordered_groups = sorted(
            grouped.items(),
            key=lambda kv: max(item[0].end_time for item in kv[1]),
            reverse=True,
        )
        for s_key, ep_rows in ordered_groups:
            ep_rows.sort(key=lambda item: item[3:])
            # Pick metadata (cover, description, channel) from the newest airing of this series.
            newest_p, newest_ch, series_name, *_ = max(ep_rows, key=lambda item: item[0].end_time)
            series_id = _stable_int_id(f'series:{s_key}', used_series_ids)
            last_mod = int(newest_p.end_time.replace(tzinfo=dt.UTC).timestamp())
            run_times = [max(0, int((p.end_time - p.start_time).total_seconds() // 60)) for p, *_ in ep_rows]
            avg_runtime = round(sum(run_times) / len(run_times)) if run_times else None
            if avg_runtime == 0:
                avg_runtime = None

            seasons_map = {}
            for p, channel, s_name, season_num, episode_num, ep_name in ep_rows:
                start_ts = p.start_time.replace(tzinfo=dt.UTC).timestamp()
                end_ts = p.end_time.replace(tzinfo=dt.UTC).timestamp()
                dur_secs = max(0, int(end_ts - start_ts))
                ep_id = _stable_int_id(
                    f'ep:{s_key}:S{season_num}:E{episode_num}' + (f':{ep_name}' if ep_name else ''), used_ep_ids)
                ep_title = (p.metadata.get('episode_title') or '').strip()
                title = ep_title or f'{s_name} S{season_num:02d}E{episode_num:02d}'
                ep_entry = {
                    'episode_id': ep_id,
                    'series_id': series_id,
                    'schedule_id': str(p.metadata['schedule_id']),
                    'prev_schedule_id': p.metadata.get('prev_schedule_id'),
                    'next_schedule_id': p.metadata.get('next_schedule_id'),
                    'prev_schedule_ids': list(p.metadata.get('prev_schedule_ids') or []),
                    'next_schedule_ids': list(p.metadata.get('next_schedule_ids') or []),
                    'channel_id': p.metadata.get('channel_id', ''),
                    'channel_name': channel['name'],
                    'archive_days': channel['archive_days'],
                    'season': season_num,
                    'episode_num': episode_num,
                    'title': title,
                    'episode_title': ep_title,
                    'description': p.description or '',
                    'poster': p.poster or '',
                    'thumbnail': p.thumbnail or '',
                    'year': str(p.year) if p.year is not None else '',
                    'start': start_ts,
                    'end': end_ts,
                    'duration_secs': dur_secs,
                }
                seasons_map.setdefault(season_num, []).append(ep_entry)
                episodes_by_id[ep_id] = ep_entry

            cover = newest_p.poster or newest_p.thumbnail or ''
            backdrop = [newest_p.thumbnail] if newest_p.thumbnail else []
            s_entry = {
                'series_id': series_id,
                'name': series_name,
                'cover': cover,
                'backdrop_path': backdrop,
                'plot': newest_p.description or '',
                'cast': ', '.join(newest_p.actors or []),
                'director': ', '.join(newest_p.directors or []),
                'genre': ', '.join(newest_p.genres or []),
                'last_modified': last_mod,
                'episode_run_time': avg_runtime,
                'category_id': newest_ch['id'],
                'seasons_map': seasons_map,
            }
            series_list.append(s_entry)
            by_id[series_id] = s_entry

        self._series_cache = {
            'at': time.time(),
            'series': series_list,
            'by_id': by_id,
            'episodes_by_id': episodes_by_id,
        }

    def vod_series(self):
        if not _archive_series_enabled():
            return []
        with self._series_lock:
            if not (self._series_cache['at'] > 0 and time.time() - self._series_cache['at'] < 300):
                self._refresh_series_cache()
            return list(self._series_cache['series'])

    def series_categories(self):
        series_items = self.vod_series()
        if not series_items:
            return []
        present = {s['category_id'] for s in series_items}
        return [(c['id'], c['name']) for c in self.channels() if c['id'] in present]

    def vod_series_info(self, series_id):
        if not _archive_series_enabled():
            return None
        try:
            key = int(series_id)
        except (TypeError, ValueError):
            return None
        with self._series_lock:
            cache_valid = self._series_cache['at'] > 0 and time.time() - self._series_cache['at'] < 300
            entry = self._series_cache['by_id'].get(key) if cache_valid else None
            if entry is None and not cache_valid:
                self._refresh_series_cache()
                entry = self._series_cache['by_id'].get(key)
            return entry

    def vod_series_episode(self, episode_id):
        if not _archive_series_enabled():
            return None
        try:
            key = int(episode_id)
        except (TypeError, ValueError):
            return None
        with self._series_lock:
            cache_valid = self._series_cache['at'] > 0 and time.time() - self._series_cache['at'] < 300
            ep = self._series_cache['episodes_by_id'].get(key) if cache_valid else None
            if ep is None and not cache_valid:
                self._refresh_series_cache()
                ep = self._series_cache['episodes_by_id'].get(key)
        if ep is None:
            return None
        now = time.time()
        if not (now - ep['archive_days'] * 86400 < ep['start'] < ep['end'] <= now):
            return None
        return ep

    def channel(self, channel_id):
        channel = next((c for c in self.channels() if c['id'] == str(channel_id)), None)
        if channel is None:
            raise NotFound()
        return channel

    def programmes(self, channel):
        key = channel['id']
        with self.lock:
            lock = self.epg_locks.setdefault(key, threading.Lock())
        with lock:
            cached = self._cached_epg(key)
            age = time.time() - cached.get('at', 0)
            if age > 15 * 60 and (time.time() >= cached.get('retry_at', 0) or age > 24 * 3600):
                now = dt.datetime.now(dt.UTC)
                try:
                    programmes = self.magio.guide_window(key, now - dt.timedelta(days=channel['archive_days']), now + dt.timedelta(days=1))
                except (IPTVException, MagioGoException, requests.RequestException) as error:
                    if not cached.get('programmes') or time.time() - cached['at'] > 24 * 3600:
                        raise
                    cached = dict(cached, retry_at=time.time() + max(60, getattr(error, 'retry_after', 300)))
                    logging.getLogger(__name__).warning('Xtream EPG refresh failed (%s); using cached programmes', type(error).__name__)
                else:
                    rows = [{
                        'id': zlib.crc32(f"{key}:{p.metadata.get('schedule_id', '')}:{p.start_time}".encode()) & 0x7fffffff,
                        'schedule_id': p.metadata.get('schedule_id'), 'title': p.title, 'description': p.description,
                        'start': int(p.start_time.replace(tzinfo=dt.UTC).timestamp()),
                        'end': int(p.end_time.replace(tzinfo=dt.UTC).timestamp()),
                        'metadata': {
                            'type': p.metadata.get('media_type', 'other'), 'original_title': p.metadata.get('original_title', ''),
                            'series_name': p.metadata.get('series_name', ''), 'episode_title': p.metadata.get('episode_title', ''),
                            'year': p.year, 'season': p.seasonNo, 'episode': p.episodeNo,
                            'poster': p.poster, 'thumbnail': p.thumbnail, 'genres': p.genres,
                            'actors': p.actors, 'directors': p.directors,
                        },
                    } for p in programmes]
                    cached = {'at': time.time(), 'programmes': rows}
                with self.lock:
                    self.data['epg'][key] = cached
                    self.data['epg'] = {k: v for k, v in self.data['epg'].items() if time.time() - v['at'] < 24 * 3600}
                    text = json.dumps(dict(cached, context=self.context))
                self._write(self._epg_path(key), text)
            for row in cached.get('programmes', []):
                subtitle = (row.get('metadata') or {}).get('episode_title')
                if subtitle:
                    row['description'] = row['description'].removeprefix(subtitle + '\n')
            return cached.get('programmes', [])


def init_xtream(app, magio, storage_dir, context):
    service = Xtream(magio, storage_dir, context)
    app.extensions['xtream'] = service
    api = Blueprint('xtream', __name__)

    @api.before_request
    def authenticate():
        if not service.enabled:
            return {'error': 'not_found'}, 404
        values = request.view_args or {}
        username = values.get('username', request.values.get('username', ''))
        password = values.get('password', request.values.get('password', ''))
        if not (hmac.compare_digest(username.encode(), os.environ['XTREAM_USERNAME'].encode()) &
                hmac.compare_digest(password.encode(), os.environ['XTREAM_PASSWORD'].encode())):
            return {'user_info': {'auth': 0}}, 401

    @api.after_request
    def no_store(response):
        response.headers['Cache-Control'] = 'no-store'
        return response

    def unavailable(error):
        if isinstance(error, ApiCooldownError):
            return {'error': 'upstream_unavailable'}, 503, {'Retry-After': str(error.retry_after)}
        current_app.logger.warning('Xtream request failed: %s', type(error).__name__)
        return {'error': 'upstream_unavailable'}, 503, {'Retry-After': '5'}

    for error in (IPTVException, MagioGoException, requests.RequestException, OSError):
        api.register_error_handler(error, unavailable)

    @api.errorhandler(404)
    def not_found(error):
        return {'error': 'not_found'}, 404

    def public_url():
        return (os.environ.get('XTREAM_PUBLIC_URL') or request.host_url).rstrip('/')

    def start_over_or_live(channel, programme):
        # Magio serves the airing on now from its start (seekable up to now) as ARCHIVE; plain live otherwise.
        if programme['schedule_id']:
            try:
                return magio.programme_stream_info(programme['schedule_id'])
            except Exception as error:
                logging.getLogger(__name__).warning('Start-over unavailable (%s); playing live', type(error).__name__)
        return magio.channel_stream_info(str(channel['id']))

    def has_archive(channel, programme):
        now = time.time()
        return bool(programme['schedule_id'] and channel['archive_days'] and
                    now - channel['archive_days'] * 86400 < programme['start'] < programme['end'] <= now)

    @api.route('/player_api.php', methods=['GET', 'POST'])
    @api.route('/player_api', methods=['GET', 'POST'])
    def player_api():
        action = request.values.get('action', '')
        if action in ('', 'get_account_info'):
            url = urlsplit(public_url())
            now = dt.datetime.now(dt.UTC)
            return {
                'user_info': {'username': os.environ['XTREAM_USERNAME'], 'password': os.environ['XTREAM_PASSWORD'],
                              'auth': 1, 'status': 'Active', 'exp_date': None, 'is_trial': '0',
                              'active_cons': '0', 'created_at': '0', 'max_connections': '0',
                              'allowed_output_formats': ['mpd', 'ts']},
                'server_info': {'url': url.hostname, 'port': str(url.port or (443 if url.scheme == 'https' else 80)),
                                'https_port': str(url.port or 443) if url.scheme == 'https' else '',
                                'server_protocol': url.scheme, 'rtmp_port': '0', 'timezone': 'UTC',
                                'timestamp_now': int(now.timestamp()), 'time_now': now.strftime('%Y-%m-%d %H:%M:%S')},
            }
        if action == 'get_live_categories':
            return [{'category_id': i, 'category_name': name, 'parent_id': 0} for i, name in service.categories()]
        if action == 'get_vod_categories':
            return [{'category_id': cid, 'category_name': name, 'parent_id': 0}
                    for cid, name in service.vod_categories()]
        if action == 'get_vod_streams':
            category = request.values.get('category_id', '')
            return [dict(num=i, name=m['name'], stream_type='movie', stream_id=m['stream_id'],
                         stream_icon=m['poster'] or m['thumbnail'], rating='', rating_5based=0,
                         added=str(int(m['end'])), category_id=m['channel_id'],
                         container_extension='m3u8', custom_sid='', direct_source='')
                    for i, m in enumerate(service.vod_movies(), 1) if category in ('', m['channel_id'])]
        if action == 'get_vod_info':
            movie = service.vod_movie(request.values.get('vod_id', ''))
            if movie is None:
                return {}
            return {
                'info': {
                    'movie_image': movie['poster'] or movie['thumbnail'],
                    'name': movie['title'],
                    'o_name': movie['original_title'],
                    'plot': movie['description'],
                    'cast': ', '.join(movie['actors']),
                    'director': ', '.join(movie['directors']),
                    'genre': ', '.join(movie['genres']),
                    'releasedate': movie['year'],
                    'rating': '',
                    'backdrop_path': [movie['thumbnail']] if movie['thumbnail'] else [],
                    'duration': _format_duration(movie['duration_secs']),
                    'duration_secs': movie['duration_secs'],
                },
                'movie_data': {
                    'stream_id': movie['stream_id'],
                    'name': movie['name'],
                    'added': str(int(movie['end'])),
                    'category_id': movie['channel_id'],
                    'container_extension': 'm3u8',
                },
            }
        if action == 'get_series_categories':
            return [{'category_id': cid, 'category_name': name, 'parent_id': 0}
                    for cid, name in service.series_categories()]
        if action == 'get_series':
            category = request.values.get('category_id', '')
            return [{
                'num': i,
                'name': s['name'],
                'series_id': s['series_id'],
                'cover': s['cover'],
                'plot': s['plot'],
                'cast': s['cast'],
                'director': s['director'],
                'genre': s['genre'],
                'last_modified': s['last_modified'],
                'rating': None,
                'rating_5based': None,
                'backdrop_path': list(s['backdrop_path']),
                'youtube_trailer': '',
                'episode_run_time': s['episode_run_time'],
                'category_id': s['category_id'],
            } for i, s in enumerate(service.vod_series(), 1) if category in ('', s['category_id'])]
        if action == 'get_series_info':
            series = service.vod_series_info(request.values.get('series_id', ''))
            if series is None:
                return {}
            seasons = []
            episodes = {}
            for season_num in sorted(series['seasons_map']):
                eps = series['seasons_map'][season_num]
                seasons.append({
                    'air_date': None,
                    'episode_count': len(eps),
                    'id': season_num,
                    'name': f'Season {season_num}',
                    'overview': '',
                    'season_number': season_num,
                    'cover': series['cover'],
                    'cover_big': series['cover'],
                })
                episodes[str(season_num)] = [{
                    'id': str(ep['episode_id']),
                    'episode_num': ep['episode_num'],
                    'title': ep['title'],
                    'container_extension': 'm3u8',
                    'info': {
                        'movie_image': ep['poster'] or ep['thumbnail'] or series['cover'],
                        'plot': ep['description'],
                        'releasedate': ep['year'] or None,
                        'rating': None,
                        'duration_secs': ep['duration_secs'],
                    },
                    'custom_sid': '',
                    'added': int(ep['end']),
                    'season': ep['season'],
                    'direct_source': '',
                } for ep in eps]
            return {
                'seasons': seasons,
                'info': {
                    'name': series['name'],
                    'cover': series['cover'],
                    'plot': series['plot'],
                    'cast': series['cast'],
                    'director': series['director'],
                    'genre': series['genre'],
                    'last_modified': series['last_modified'],
                    'rating': None,
                    'rating_5based': None,
                    'backdrop_path': list(series['backdrop_path']),
                    'youtube_trailer': '',
                    'episode_run_time': series['episode_run_time'],
                    'category_id': series['category_id'],
                    'tmdb': None,
                    'imdb': None,
                },
                'episodes': episodes,
            }
        if action == 'get_live_streams':
            category = request.values.get('category_id', '')
            return [dict(num=i, name=c['name'], stream_type='live', stream_id=int(c['id']), stream_icon=c['logo'],
                         epg_channel_id=c['id'], added='0', category_id=c['category_id'],
                         container_extension='mpd',
                         custom_sid='', tv_archive=int(c['archive_days'] > 0), direct_source='',
                         tv_archive_duration=c['archive_days'], is_adult='0')
                    for i, c in enumerate(service.channels(), 1) if category in ('', c['category_id'])]
        if action in ('get_short_epg', 'get_simple_data_table', 'get_simple_date_table'):
            if action == 'get_short_epg':
                try:
                    limit = min(100, max(1, int(request.values.get('limit', '4'))))
                except ValueError:
                    return {'error': 'invalid_limit'}, 400
            channel = service.channel(request.values.get('stream_id', ''))
            rows = service.programmes(channel)
            if action == 'get_short_epg':
                rows = [p for p in rows if p['end'] > time.time()][:limit]
            else:
                # The full table, like other Xtream servers: catch-up plus what is on now and later,
                # which AIOStreams/Stremio need to list and play the programme on air.
                rows = [p for p in rows if has_archive(channel, p) or p['end'] > time.time()]
            return {'epg_listings': [{
                'id': str(p['id']), 'epg_id': channel['id'], 'channel_id': channel['id'], 'lang': 'sk',
                'title': base64.b64encode(p['title'].encode()).decode(),
                'description': base64.b64encode(p['description'].encode()).decode(),
                'start': dt.datetime.fromtimestamp(p['start'], dt.UTC).strftime('%Y-%m-%d %H:%M:%S'),
                'end': dt.datetime.fromtimestamp(p['end'], dt.UTC).strftime('%Y-%m-%d %H:%M:%S'),
                'start_timestamp': str(p['start']), 'stop_timestamp': str(p['end']),
                'now_playing': int(p['start'] <= time.time() < p['end']), 'has_archive': int(has_archive(channel, p)),
                'programme_metadata': p.get('metadata'),
            } for p in rows]}
        return {'error': 'unsupported_action'}, 400

    @api.route('/<username>/<password>/<int:channel_id>')
    @api.route('/<username>/<password>/<int:channel_id>.mpd')
    @api.route('/live/<username>/<password>/<int:channel_id>')
    @api.route('/live/<username>/<password>/<int:channel_id>.mpd')
    # AIOStreams only offers m3u8/ts for Xtream live; answer .ts with the DASH manifest, as for catch-up.
    @api.route('/live/<username>/<password>/<int:channel_id>.ts')
    @api.route('/live/<username>/<password>/<int:channel_id>.m3u8', defaults={'hls': True}, methods=['GET', 'HEAD', 'OPTIONS'])
    def live(username, password, channel_id, hls=False):
        if request.method == 'OPTIONS':
            from dash_proxy import apply_cors_headers
            return apply_cors_headers(Response(status=204))
        service.channel(channel_id)
        proxy_fn = proxy_hls_master if hls else proxy_manifest
        return proxy_fn(lambda: magio.channel_stream_info(str(channel_id)), public_url(), str(channel_id))

    @api.route('/live/<username>/<password>/<int:channel_id>.<extension>')
    @api.route('/timeshift/<username>/<password>/<duration>/<start>/<int:channel_id>.<extension>')
    def unsupported_output(username, password, channel_id, extension, duration=None, start=None):
        return {'error': 'unsupported_output', 'supported': ['mpd', 'm3u8']}, 415

    @api.route('/streaming/timeshift.php')
    @api.route('/timeshift/<username>/<password>/<duration>/<start>/<int:channel_id>')
    @api.route('/timeshift/<username>/<password>/<duration>/<start>/<int:channel_id>.mpd')
    # AIOStreams Xtream builtin always requests catch-up as .ts; answer with the DASH manifest anyway.
    @api.route('/timeshift/<username>/<password>/<duration>/<start>/<int:channel_id>.ts')
    @api.route('/timeshift/<username>/<password>/<duration>/<start>/<int:channel_id>.m3u8', defaults={'hls': True}, methods=['GET', 'HEAD', 'OPTIONS'])
    def timeshift(username=None, password=None, duration=None, start=None, channel_id=None, hls=False):
        if request.method == 'OPTIONS':
            from dash_proxy import apply_cors_headers
            return apply_cors_headers(Response(status=204))
        try:
            start = dt.datetime.strptime(start or request.args.get('start', ''), '%Y-%m-%d:%H-%M').replace(tzinfo=dt.UTC).timestamp()
            minutes = int(duration or request.args.get('duration', '0'))
            if not 1 <= minutes <= 1440:
                raise ValueError()
        except ValueError:
            return {'error': 'invalid_timeshift_range'}, 400
        channel = service.channel(channel_id if channel_id is not None else request.args.get('stream', ''))
        if not channel['archive_days']:
            return {'error': 'archive_unavailable'}, 404
        programme = next((p for p in service.programmes(channel) if int(p['start'] // 60) == int(start // 60)), None)
        # Stremio and AIOStreams ask for the programme on air as catch-up; there is none yet, so play live.
        if programme is not None and programme['start'] <= time.time() < programme['end']:
            proxy_fn = proxy_hls_master if hls else proxy_manifest
            try:
                return proxy_fn(lambda: start_over_or_live(channel, programme), public_url(),
                                f"startover:{channel['id']}:{programme['schedule_id']}")
            except HTTPException as error:
                if error.code != 502:
                    raise
                logging.getLogger(__name__).warning('Start-over manifest unavailable; playing live')
                return proxy_fn(lambda: magio.channel_stream_info(str(channel['id'])), public_url(),
                                str(channel['id']))
        if programme is None or not has_archive(channel, programme):
            return {'error': 'archive_unavailable'}, 404
        if abs(minutes - math.ceil((programme['end'] - programme['start']) / 60)) > 1:
            return {'error': 'programme_boundaries_required'}, 416
        schedule_id = programme['schedule_id']
        proxy_fn = proxy_hls_master if hls else proxy_manifest
        return proxy_fn(lambda: magio.programme_stream_info(schedule_id), public_url(), f"archive:{channel['id']}:{schedule_id}")

    def _serve_archive_vod(entry, hls):
        if entry is None:
            return {'error': 'archive_unavailable'}, 404
        if hls:
            prev_parts = _roll_parts_spec(
                'prev', entry.get('prev_schedule_ids'), entry.get('prev_schedule_id'),
                _archive_vod_preroll_seconds(), magio,
            )
            next_parts = _roll_parts_spec(
                'next', entry.get('next_schedule_ids'), entry.get('next_schedule_id'),
                _archive_vod_postroll_seconds(), magio,
            )
            if prev_parts or next_parts:
                main_sid = entry['schedule_id']
                parts_spec = (
                    prev_parts
                    + [('main', lambda s=main_sid: magio.programme_stream_info(s), 'full', 0)]
                    + next_parts
                )
                return proxy_hls_stitched_master(
                    parts_spec, public_url(), f"archive-vod:{entry['channel_id']}:{main_sid}",
                )
            return proxy_hls_master(lambda: magio.programme_stream_info(entry['schedule_id']), public_url(),
                                    f"archive:{entry['channel_id']}:{entry['schedule_id']}")
        return proxy_manifest(lambda: magio.programme_stream_info(entry['schedule_id']), public_url(),
                              f"archive:{entry['channel_id']}:{entry['schedule_id']}")

    @api.route('/movie/<username>/<password>/<int:vod_id>', defaults={'hls': False})
    @api.route('/movie/<username>/<password>/<int:vod_id>.mpd', defaults={'hls': False})
    @api.route('/movie/<username>/<password>/<int:vod_id>.m3u8', defaults={'hls': True}, methods=['GET', 'HEAD', 'OPTIONS'])
    def movie(username, password, vod_id, hls=False):
        if request.method == 'OPTIONS':
            from dash_proxy import apply_cors_headers
            return apply_cors_headers(Response(status=204))
        return _serve_archive_vod(service.vod_movie(vod_id), hls)

    @api.route('/movie/<username>/<password>/<int:vod_id>.<extension>')
    def unsupported_movie_output(username, password, vod_id, extension):
        return {'error': 'unsupported_output', 'supported': ['m3u8', 'mpd']}, 415

    @api.route('/series/<username>/<password>/<int:episode_id>', defaults={'hls': False})
    @api.route('/series/<username>/<password>/<int:episode_id>.mpd', defaults={'hls': False})
    @api.route('/series/<username>/<password>/<int:episode_id>.m3u8', defaults={'hls': True}, methods=['GET', 'HEAD', 'OPTIONS'])
    def series_episode(username, password, episode_id, hls=False):
        if request.method == 'OPTIONS':
            from dash_proxy import apply_cors_headers
            return apply_cors_headers(Response(status=204))
        return _serve_archive_vod(service.vod_series_episode(episode_id), hls)

    @api.route('/series/<username>/<password>/<int:episode_id>.<extension>')
    def unsupported_series_output(username, password, episode_id, extension):
        return {'error': 'unsupported_output', 'supported': ['m3u8', 'mpd']}, 415

    @api.route('/xmltv.php')
    def xmltv():
        path = Path('public/magioGuide.xmltv')
        if not path.is_file():
            return {'error': 'guide_not_ready'}, 503, {'Retry-After': '5'}
        return send_file(path.resolve(), mimetype='application/xml')

    @api.route('/get.php')
    def playlist():
        output = request.args.get('output', 'mpd')
        if output not in ('mpd', 'm3u8'):
            return {'error': 'unsupported_output', 'supported': ['mpd', 'm3u8']}, 400
        quality = request.args.get('quality', 'all')
        if quality not in ('all', 'best'):
            return {'error': 'invalid_quality', 'supported': ['all', 'best']}, 400
        quality_suffix = '?quality=best' if quality == 'best' else ''
        username, password = (quote(os.environ[key], safe='') for key in ('XTREAM_USERNAME', 'XTREAM_PASSWORD'))
        epg = public_url() + '/xmltv.php?' + urlencode({'username': os.environ['XTREAM_USERNAME'], 'password': os.environ['XTREAM_PASSWORD']})
        lines = [f'#EXTM3U x-tvg-url="{epg}"']
        for c in service.channels():
            name = c['name'].replace('\r', '').replace('\n', '')
            logo = c['logo'].replace('"', '%22').replace('\r', '').replace('\n', '')
            group = c['category'].replace('"', "'").replace('\r', '').replace('\n', '')
            lines.extend([f'#EXTINF:-1 tvg-id="{c["id"]}" tvg-logo="{logo}" group-title="{group}",{name}',
                          f'{public_url()}/live/{username}/{password}/{c["id"]}.{output}{quality_suffix}'])
        return Response('\n'.join(lines) + '\n', mimetype='application/x-mpegURL')

    app.register_blueprint(api)
    return service
