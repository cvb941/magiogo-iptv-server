import datetime
import os
import random
import re
import time
import requests
import json
import threading
import logging
import copy
import math
from contextlib import contextmanager
from concurrent.futures import CancelledError

try:
    from typing import List
except:
    pass

from builtins import super
from urllib3.util.retry import Retry
from requests.adapters import HTTPAdapter
from client import *
from diagnostics import Diagnostics, utc_time
from parse_season_number import parse_season_number
import datetime

UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:137.0) Gecko/20100101 Firefox/137.0'
STREAM_PROFILE = 'p4'
# Magio keeps 7 days of catch-up.
MAGIO_ARCHIVE_DAYS = 7
# Magio's 429 on stream-url clears within seconds although it asks for a minute.
PLAYBACK_RATE_LIMIT_RETRY_SECONDS = 4


class MagioGoException(Exception):
    def __init__(self, id, text):
        self.id = id
        self.text = text


class ApiCooldownError(NetConnectionError):
    def __init__(self, seconds):
        self.retry_after = max(1, math.ceil(seconds))
        super().__init__('Magio API is temporarily unavailable')


class MagioGoSessionData:
    def __init__(self):
        self.access_token = ''
        self.refresh_token = ''
        self.expires_in = 0
        self.type = ''
        self.authenticated_at = 0


class MagioGoDevice:
    def __init__(self):
        self.id = ''
        self.name = ''
        self.expiration_time = None
        self.is_this = False


class MagioGoRecording:
    def __init__(self):
        self.id = ''
        self.programme = None


class MagioGo(IPTVClient):

    def __init__(self, storage_dir, user_name, password, device_type='OTT_STB', device_name='Magio IPTV Server', app_version=None,
                 archive_days=MAGIO_ARCHIVE_DAYS):
        self._user_name = user_name
        self._password = password
        self._device = device_name
        self._deviceType = device_type
        self._appVersion = app_version or ('5.0.0' if self._deviceType == 'OTT_ANDROID' else '0.0.0')
        self._archive_days = archive_days
        self._data = MagioGoSessionData()
        self.diagnostics = Diagnostics()
        self._auth_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._api_condition = threading.Condition()
        self._api_foreground = 0
        self._api_next_request = 0
        self._api_guide_interval = 6
        self._api_background_after = time.monotonic() + self._api_guide_interval
        self._epg_days = {}
        self._guide_lock = threading.Lock()
        self._guide_filler = None
        super().__init__(storage_dir, '%s.session' % self._user_name)
        self._guide_dir = os.path.join(self._storage_path, 'guide')
        self._epg_days = self._load_guide_days()

    def _check_response(self, resp):
        if resp.get('success', False):
            return

        error_code = resp.get('errorCode')
        self.diagnostics.record('api_errors', error_type='UserInvalidException' if error_code == 'INVALID_CREDENTIALS' else 'MagioGoException')
        if error_code == 'RATE_LIMIT_EXCEEDED':
            self.diagnostics.record('api_rate_limits')
        if error_code == 'INVALID_CREDENTIALS':
            raise UserInvalidException()
        raise MagioGoException(error_code, resp.get('errorMessage'))

    @staticmethod
    def _token_session(resp, previous=None, authenticated=True):
        token = resp.get('token')
        fields = ('accessToken', 'type', 'refreshToken') if authenticated else ('accessToken', 'type')
        if not isinstance(token, dict) or any(not isinstance(token.get(field), str) or not token[field] for field in fields):
            raise MagioGoException('INVALID_TOKEN_RESPONSE', 'Incomplete Magio authentication response')
        expires = token.get('expiresIn', 0)
        if authenticated and (type(expires) not in (int, float) or not time.time() * 1000 < expires < float('inf')):
            raise MagioGoException('INVALID_TOKEN_RESPONSE', 'Invalid Magio token expiration')
        data = copy.deepcopy(previous) if previous is not None else MagioGoSessionData()
        data.access_token = token['accessToken']
        data.type = token['type']
        data.refresh_token = token.get('refreshToken', '')
        data.expires_in = expires
        return data

    def _auth_headers(self, data=None):
        data = self._data if data is None else data
        return {
            'Authorization': f"{data.type} {data.access_token}",
            'X-ClientId': '-1',
            'Origin': 'https://www.magiogo.sk',
            'Pragma': 'no-cache',
            'Referer': 'https://www.magiogo.sk/',
            'Sec-Fetch-Mode': 'cors',
            'Sec-Fetch-Site': 'cross-site',
            'User-Agent': UA,
        }

    def authentication_status(self):
        data = self._data.__dict__
        try:
            with open(self._storage_file, encoding='utf-8') as source:
                saved = json.load(source)
            if isinstance(saved, dict):
                data = saved
        except (OSError, ValueError):
            pass
        expires = data.get('expires_in', 0)
        try:
            expires = expires / 1000 if type(expires) in (int, float) else 0
        except OverflowError:
            expires = 0
        present = all(isinstance(data.get(key), str) and data[key] for key in ('access_token', 'refresh_token', 'type'))
        return {
            'token_unexpired': bool(present and time.time() < expires < float('inf')),
            'expires_at': utc_time(expires), 'last_success': utc_time(data.get('authenticated_at')),
        }

    @staticmethod
    def _request():
        session = requests.Session()
        session.mount('https://', HTTPAdapter(max_retries=Retry(
            total=2, status=0, backoff_factor=1, backoff_max=5,
            respect_retry_after_header=False, raise_on_status=False,
        )))
        return session

    @contextmanager
    def _api_slot(self, background=False, max_wait=None):
        with self._api_condition:
            if not background:
                self._api_foreground += 1
                self._api_condition.notify_all()
        try:
            with self._api_condition:
                while True:
                    if self._stop_event.is_set():
                        raise CancelledError()
                    delay = self._api_next_request - time.monotonic()
                    if background:
                        delay = max(delay, self._api_background_after - time.monotonic())
                        if self._api_foreground:
                            self._api_condition.wait()
                            continue
                    if delay <= 0:
                        break
                    if max_wait is not None and delay > max_wait:
                        raise ApiCooldownError(delay)
                    self._api_condition.wait(delay)
                now = time.monotonic()
                self._api_next_request = now + 1
                self._api_background_after = max(self._api_background_after, now + self._api_guide_interval)
            self.diagnostics.record('api_requests')
            yield
        finally:
            with self._api_condition:
                if not background:
                    self._api_foreground -= 1
                self._api_condition.notify_all()

    def stop(self):
        self._stop_event.set()
        with self._api_condition:
            self._api_condition.notify_all()

    def _apply_api_cooldown(self, response, attempt=0, background=False, playback=False):
        if response.status_code >= 400:
            self.diagnostics.record('api_errors', status=response.status_code)
        if response.status_code not in (429, 500, 502, 503, 504):
            return False
        delay = Retry().get_retry_after(response)
        delay = delay if delay is not None else min(2 ** (attempt + 1), 5)
        with self._api_condition:
            shared_delay = delay
            if response.status_code == 429 and (background or playback):
                # The guide still waits the full Retry-After; playback only briefly.
                shared_delay = min(delay, PLAYBACK_RATE_LIMIT_RETRY_SECONDS)
            self._api_next_request = max(self._api_next_request, time.monotonic() + shared_delay)
            if response.status_code == 429:
                self.diagnostics.record('api_rate_limits', status=429)
                self._api_guide_interval = min(self._api_guide_interval * 2, 60)
                self._api_background_after = max(self._api_background_after, time.monotonic() + delay)
            self._api_condition.notify_all()
        logging.getLogger(__name__).warning('Magio API returned %s for %s; next request in %.1fs', response.status_code, response.request.path_url.split('?')[0] if response.request is not None else '?', delay)
        return True

    def _get(self, url, params=None, background=False, max_wait=None, playback=False, **kwargs):
        kwargs.setdefault('timeout', (5, 15))
        try:
            with self._request() as session:
                for attempt in range(3):
                    with self._api_slot(background, max_wait), session.get(url, params=params, **kwargs) as response:
                        retry = self._apply_api_cooldown(response, attempt, background, playback)
                        if retry and max_wait is not None and self._api_next_request - time.monotonic() > max_wait:
                            raise ApiCooldownError(self._api_next_request - time.monotonic())
                        if retry and attempt < 2:
                            continue
                        response.raise_for_status()
                        resp = response.json()
                        break
            self._check_response(resp)
            return resp
        except requests.RequestException as err:
            if not isinstance(err, requests.HTTPError):
                self.diagnostics.record('api_errors', error_type=type(err).__name__)
            raise NetConnectionError(str(err))

    def _post(self, url, data=None, json=None, max_wait=None, **kwargs):
        kwargs.setdefault('timeout', (5, 15))
        try:
            with self._api_slot(max_wait=max_wait), self._request() as session:
                with session.post(url, data=data, json=json, **kwargs) as response:
                    self._apply_api_cooldown(response)
                    if max_wait is not None and response.status_code in (429, 503):
                        raise ApiCooldownError(self._api_next_request - time.monotonic())
                    response.raise_for_status()
                    resp = response.json()
            self._check_response(resp)
            return resp
        except requests.RequestException as err:
            if not isinstance(err, requests.HTTPError):
                self.diagnostics.record('api_errors', error_type=type(err).__name__)
            raise NetConnectionError(str(err)) from err

    def _init_and_login(self, max_wait=None):
        # INIT: register this "device"
        initialized = self._post(
            'https://skgo.magio.tv/v2/auth/init',
            max_wait=max_wait,
                params={
                    'dsid': f"Netscape.{int(time.time())}.{random.random()}",
                    'deviceName': self._device,
                    'deviceType': self._deviceType,
                    'osVersion': '0.0.0',
                    'appVersion': self._appVersion,
                    'language': 'SK'
            },
            headers={
                'X-ClientId': '-1',
                'Origin': 'https://www.magiogo.sk',
                'Pragma': 'no-cache',
                'Referer': 'https://www.magiogo.sk/',
                'Sec-Fetch-Mode': 'cors',
                'Sec-Fetch-Site': 'cross-site',
                'User-Agent': UA,
            }
        )

        login_body = json.dumps(
            {'loginOrNickname': self._user_name, 'password': self._password},
            separators=(',', ':')
        )
        temporary = self._token_session(initialized, authenticated=False)
        return self._post(
            'https://skgo.magio.tv/v2/auth/login',
            max_wait=max_wait,
            data=login_body,
            headers={
                **self._auth_headers(temporary),
                'Content-Type': 'application/json',
            }
        )

    def _login(self, max_wait=None):
        if max_wait is not None and self._api_next_request - time.monotonic() > max_wait:
            raise ApiCooldownError(self._api_next_request - time.monotonic())
        with self._auth_lock:
            if not self._user_name or not self._password:
                raise UserNotDefinedException
            saved = copy.deepcopy(self._data)
            self._load_session(saved)
            saved.__dict__.pop('stream_qualities', None)
            has_tokens = all(isinstance(value, str) and value for value in (saved.access_token, saved.refresh_token, saved.type))
            if has_tokens and type(saved.expires_in) in (int, float) and time.time() * 1000 < saved.expires_in < float('inf'):
                self._data = saved
                return
            with self.diagnostics.operation('auth'):
                if has_tokens:
                    try:
                        response = self._post(
                            'https://skgo.magio.tv/v2/auth/tokens',
                            max_wait=max_wait,
                            json={'refreshToken': saved.refresh_token},
                            headers=self._auth_headers(saved)
                        )
                    except (MagioGoException, UserInvalidException, NetConnectionError) as error:
                        if isinstance(error, NetConnectionError):
                            rejected = getattr(error.__cause__, 'response', None)
                            if rejected is None or rejected.status_code not in (401, 403):
                                raise
                        elif isinstance(error, MagioGoException) and error.id == 'RATE_LIMIT_EXCEEDED':
                            raise
                        response = self._init_and_login(max_wait=max_wait)
                else:
                    response = self._init_and_login(max_wait=max_wait)
                candidate = self._token_session(response, saved)
                candidate.authenticated_at = time.time()
                self._store_session(candidate)
                self._data = candidate

    def channels(self, progress=dummy_progress, max_wait=None):
        self._login(max_wait=max_wait)

        progress(0)

        resp = self._get('https://skgo.magio.tv/v2/television/channels',
                         max_wait=max_wait,
                         params={'list': 'LIVE', 'queryScope': 'LIVE'},
                         headers=self._auth_headers())
        categories = self.channel_categories(max_wait=max_wait)
        ret = []
        for i in resp['items']:
            i = i['channel']
            c = Channel()
            c.id = str(i['channelId'])
            c.name = i['name']
            c.logo = i['logoUrl']
            if i['hasArchive']:
                c.archive_days = self.archive_days()
            c.category_id, c.category = categories.get(c.id, ('', ''))
            ret.append(c)

        progress(100)

        return ret

    def channel_categories(self, max_wait=None):
        """{channel id: (category id, category name)} from the app's channel categories ("Všeobecné", "Športové"...);
        a channel listed in several keeps the first. Best effort: no categories when Magio does not answer."""
        try:
            resp = self._get('https://skgo.magio.tv/home/categories', max_wait=max_wait, params={'language': 'sk'},
                             headers=self._auth_headers())
            out = {}
            for category in resp.get('categories') or []:
                for channel in category.get('channels') or []:
                    out.setdefault(str(channel['channelId']), (str(category['id']), category['name']))
            return out
        except Exception as error:  # noqa: BLE001 - the channel list must not depend on it
            print(f'Magio channel categories unavailable: {type(error).__name__}')
            return {}

    def channel_stream_info(self, channel_id, programme_id=None):
        return self._stream_info('LIVE', channel_id)

    def programme_stream_info(self, programme_id):
        # ARCHIVE expects the airing's scheduleId, not the reusable programId.
        return self._stream_info('ARCHIVE', programme_id)

    def _stream_info(self, service, stream_id):
        self._login(max_wait=5)
        resp = self._get('https://skgo.magio.tv/v2/television/stream-url',
                         max_wait=5, playback=True,
                         params={'service': service,
                                 'name': self._device,
                                 'devtype': self._deviceType,
                                 'id': stream_id,
                                 'prof': STREAM_PROFILE,
                                 'ecid': '',
                                 'drm': 'verimatrix'},
                         headers=self._auth_headers())
        si = StreamInfo()
        si.url = resp['url']
        si.manifest_type = 'mpd' if si.url.find('.mpd') > 0 else 'm3u'
        si.user_agent = UA
        si.live = service == 'LIVE'
        return si

    @staticmethod
    def _strptime(date_string, format):
        # https://forum.kodi.tv/showthread.php?tid=112916 it's insane !!!
        try:
            return datetime.datetime.strptime(date_string, format)
        except TypeError:
            import time as ptime
            return datetime.datetime(*(ptime.strptime(date_string, format)[0:6]))

    def epg(self, channels, from_date, to_date, progress=dummy_progress):
        self._login()
        ret = {}

        progress(0)

        from_date = from_date.replace(hour=0, minute=0, second=0, microsecond=0)
        to_date = to_date.replace(hour=0, minute=0, second=0, microsecond=0) + datetime.timedelta(days=1)
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

        days = int((to_date - from_date).days)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self._epg_days = {day: cached for day, cached in self._epg_days.items()
                          if day >= from_date - datetime.timedelta(days=self._archive_days + 1)}

        for n in range(days):
            progress((100 // days) * (n + 1))

            current_day = from_date + datetime.timedelta(n)
            cached = self._epg_days.get(current_day)
            # Future days are fetched once; today is refetched, but not again when a failed refresh is retried.
            if cached is None or current_day <= today and self._guide_day_stale(current_day, now):
                self._store_guide_day(current_day, self._epg_day(current_day))

            for p in self._epg_days[current_day][1]:
                channel = str(p['channel']['id'])

                if channel not in channels:
                    continue

                if channel not in ret:
                    ret[channel] = []

                ret[channel].append(self._scheduled_programme(p, now))

        return ret

    def _epg_day(self, day):
        filter = 'startTime=ge=%sT00:00:00.000Z;startTime=le=%sT00:59:59.999Z' % (
            day.strftime("%Y-%m-%d"), (day + datetime.timedelta(days=1)).strftime("%Y-%m-%d"))
        airings = []
        fetch_more = True
        offset = 0
        while fetch_more:
            resp = self._get('https://skgo.magio.tv/v2/television/epg',
                             params={'filter': filter, 'limit': '100', 'offset': offset, 'list': 'LIVE'},
                             headers=self._auth_headers(), background=True)

            offset += len(resp['items'])
            fetch_more = bool(resp['items']) and offset < resp['totalCount']

            for i in resp['items']:
                airings.extend(i['programs'])
        return airings

    def _guide_file(self, day):
        return os.path.join(self._guide_dir, day.strftime('%Y-%m-%d') + '.json')

    def _oldest_guide_day(self):
        today = datetime.datetime.now(datetime.UTC).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        return today - datetime.timedelta(days=self._archive_days + 2)

    def _load_guide_days(self):
        days = {}
        try:
            names = os.listdir(self._guide_dir)
        except OSError:
            return days
        oldest = self._oldest_guide_day()
        for name in names:
            path = os.path.join(self._guide_dir, name)
            try:
                day = datetime.datetime.strptime(name, '%Y-%m-%d.json')
                if day < oldest:
                    os.remove(path)
                    continue
                with open(path, encoding='utf-8') as f:
                    airings = json.load(f)
                age = time.time() - os.path.getmtime(path)
            except (OSError, ValueError):
                continue
            days[day] = (time.monotonic() - age, airings)
        return days

    def _store_guide_day(self, day, airings):
        self._epg_days[day] = (time.monotonic(), airings)
        try:
            os.makedirs(self._guide_dir, mode=0o700, exist_ok=True)
            path = self._guide_file(day)
            with open(path + '.tmp', 'w', encoding='utf-8') as f:
                json.dump(airings, f)
            os.replace(path + '.tmp', path)
            oldest = self._oldest_guide_day().strftime('%Y-%m-%d.json')
            for name in os.listdir(self._guide_dir):
                if name.endswith('.json') and name < oldest:
                    os.remove(os.path.join(self._guide_dir, name))
        except OSError as error:
            logging.getLogger(__name__).warning('Could not save guide day (%s)', type(error).__name__)

    def _guide_days_needed(self, date_from, date_to):
        first = date_from.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        last = date_to.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        return [first + datetime.timedelta(days=n) for n in range((last - first).days + 1)]

    def _guide_day_stale(self, day, now):
        cached = self._epg_days.get(day)
        if cached is None:
            return True
        # Finished days never change; today and later are refreshed hourly, like the XMLTV guide.
        return day + datetime.timedelta(days=1, hours=2) > now and time.monotonic() - cached[0] > 3600

    def _fill_guide(self, days):
        try:
            for day in days:
                self._login()
                self._store_guide_day(day, self._epg_day(day))
        except CancelledError:
            pass
        except Exception as error:
            logging.getLogger(__name__).warning('Background guide fetch failed (%s)', type(error).__name__)
        finally:
            with self._guide_lock:
                self._guide_filler = None

    def guide_window(self, channel_id, date_from, date_to):
        # Serve one channel from the guide fetched a day at a time for every channel at once, shared
        # with the XMLTV refresh. Missing days are fetched by one paced background thread instead of
        # once per channel, which runs into Magio's rate limit with ~150 channels.
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        days = self._guide_days_needed(date_from, date_to)
        with self._guide_lock:
            stale = [day for day in days if self._guide_day_stale(day, now)]
            if stale and self._guide_filler is None:
                stale.sort(key=lambda day: abs((day - today).days))
                self._guide_filler = threading.Thread(target=self._fill_guide, args=(stale,), daemon=True,
                                                      name='xtream-guide')
                self._guide_filler.start()
            if today in days and today not in self._epg_days:
                raise ApiCooldownError(30)
            airings = [a for day in days if day in self._epg_days for a in self._epg_days[day][1]
                       if str(a['channel']['id']) == str(channel_id)]
        programmes, seen = [], set()
        start_ms, end_ms = date_from.timestamp() * 1000, date_to.timestamp() * 1000
        for airing in airings:
            identity = (airing.get('scheduleId'), airing['startTimeUTC'])
            if identity in seen or airing['endTimeUTC'] < start_ms or airing['startTimeUTC'] > end_ms:
                continue
            seen.add(identity)
            programmes.append(self._scheduled_programme(airing, now))
        return sorted(programmes, key=lambda p: p.start_time)

    @staticmethod
    def _build_adjacent_schedules(all_airings, channel_archive_days, now_ms):
        """Build prev/next neighbouring schedule chains per airing for HLS pre-roll/post-roll."""
        by_channel = {}
        seen_sched = set()
        for airing in all_airings:
            cid = str((airing.get('channel') or {}).get('id') or '')
            sched = airing.get('scheduleId')
            if cid in channel_archive_days and sched is not None:
                start_ms = airing.get('startTimeUTC', 0)
                end_ms = airing.get('endTimeUTC', 0)
                sched_key = (cid, str(sched), start_ms)
                if sched_key not in seen_sched and start_ms < end_ms:
                    seen_sched.add(sched_key)
                    by_channel.setdefault(cid, []).append((start_ms, end_ms, str(sched)))

        adj_by_sched = {}
        for cid, entries in by_channel.items():
            entries.sort(key=lambda e: e[0])
            days = channel_archive_days.get(cid, 0)
            oldest_ms = now_ms - days * 86400 * 1000
            for i, (st_ms, en_ms, sid_str) in enumerate(entries):
                prev_list = []
                total_prev = 0
                seen_sids = {sid_str}
                cur_st = st_ms
                j = i - 1
                while j >= 0 and len(prev_list) < 4 and total_prev < 1800:
                    p_st, p_en, p_sid = entries[j]
                    if p_st <= oldest_ms or abs(cur_st - p_en) > 120_000 or p_sid in seen_sids:
                        break
                    dur = max(1, int((p_en - p_st) // 1000))
                    prev_list.append((p_sid, dur))
                    seen_sids.add(p_sid)
                    total_prev += dur
                    cur_st = p_st
                    j -= 1
                prev_list.reverse()

                next_list = []
                total_next = 0
                seen_sids = {sid_str}
                cur_en = en_ms
                j = i + 1
                while j < len(entries) and len(next_list) < 4 and total_next < 1800:
                    n_st, n_en, n_sid = entries[j]
                    if n_st >= now_ms or abs(n_st - cur_en) > 120_000 or n_sid in seen_sids:
                        break
                    dur = max(1, int((n_en - n_st) // 1000))
                    next_list.append((n_sid, dur))
                    seen_sids.add(n_sid)
                    total_next += dur
                    cur_en = n_en
                    j += 1
                adj_by_sched[(cid, sid_str, st_ms)] = (prev_list, next_list)
        return adj_by_sched

    def archive_movies(self, channel_archive_days, min_duration_seconds=480):
        """Return finished archive movies from cached guide days without calling Magio.

        Cross-checks ``seriesId`` across the whole guide so series/shows missing ``episodeId``
        on an individual airing are excluded, filters out short spots, and attaches adjacent
        ``prev_schedule_id`` / ``next_schedule_id`` values for HLS pre-roll/post-roll stitching.
        """
        if not channel_archive_days:
            return []
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        now_ms = now.replace(tzinfo=datetime.UTC).timestamp() * 1000
        min_duration_ms = max(0, int(min_duration_seconds)) * 1000
        with self._guide_lock:
            all_airings = [a for cached in self._epg_days.values() for a in cached[1]]

        series_ids = set()
        series_titles = {}
        series_years = {}

        for airing in all_airings:
            pi = airing.get('program') or {}
            pv = pi.get('programValue') or {}
            mscname = (pi.get('programCategory') or {}).get('mscname') or ''
            raw_series_id = pv.get('seriesId')
            if raw_series_id is not None:
                sid_key = str(raw_series_id)
                if (pv.get('episodeId') is not None
                        or pv.get('seasonNumber') is not None
                        or mscname in ('MSEPGC_Series', 'EPG_CATEGORIES_V2_ID.1L')):
                    series_ids.add(sid_key)
                title_norm = (pi.get('title') or '').strip().lower()
                if title_norm:
                    series_titles.setdefault(sid_key, set()).add(title_norm)
                year_val = pv.get('creationYear')
                if year_val is not None and str(year_val).strip():
                    series_years.setdefault(sid_key, set()).add(str(year_val).strip())

        for sid_key, titles in series_titles.items():
            if len(titles) >= 2 and len(series_years.get(sid_key, ())) <= 1:
                series_ids.add(sid_key)

        adj_by_sched = self._build_adjacent_schedules(all_airings, channel_archive_days, now_ms)

        movies, seen = [], set()
        for airing in all_airings:
            cid = str((airing.get('channel') or {}).get('id') or '')
            days = channel_archive_days.get(cid, 0)
            if days <= 0 or airing.get('scheduleId') is None:
                continue
            start_ms = airing.get('startTimeUTC', 0)
            end_ms = airing.get('endTimeUTC', 0)
            if not (now_ms - days * 86400 * 1000 < start_ms < end_ms <= now_ms):
                continue
            if end_ms - start_ms < min_duration_ms:
                continue
            pi = airing.get('program') or {}
            pv = pi.get('programValue') or {}
            if pv.get('seriesId') is not None and str(pv['seriesId']) in series_ids:
                continue
            identity = (airing.get('scheduleId'), start_ms)
            if identity in seen:
                continue
            seen.add(identity)
            programme = self._scheduled_programme(airing, now)
            mscname = (pi.get('programCategory') or {}).get('mscname') or ''
            is_kids_movie = (
                programme.episodeNo is None
                and (mscname == 'MSEPGC_Kids' or mscname.startswith('EPG_CATEGORIES_V2_ID.5'))
            )
            is_feature_doc_or_musical = (
                programme.episodeNo is None
                and mscname in ('EPG_CATEGORIES_V2_ID.23', 'EPG_CATEGORIES_V2_ID.65')
                and programme.year is not None
                and (end_ms - start_ms) >= 3600 * 1000
            )
            # Some channels (TVP) never send seriesId, so their shows look the same as a movie with a
            # stray episodeId. Those are titled "Show - episode" and mostly shorter than a movie.
            is_stray_episode_movie = (
                pv.get('seriesId') is None
                and pv.get('seasonNumber') is None
                and programme.year is not None
                and (end_ms - start_ms) >= 3600 * 1000
                and not re.search(r'\s-(\s|$)', pi.get('title') or '')
                and (
                    mscname == 'MSEPGC_MV'
                    or (mscname.startswith('EPG_CATEGORIES_V2_ID.1')
                        and mscname not in ('EPG_CATEGORIES_V2_ID.1J', 'EPG_CATEGORIES_V2_ID.1K', 'EPG_CATEGORIES_V2_ID.1L'))
                )
            )
            if (programme.metadata.get('media_type') != 'movie'
                    and not is_kids_movie
                    and not is_feature_doc_or_musical
                    and not is_stray_episode_movie):
                continue
            sid_str = str(airing['scheduleId'])
            prev_list, next_list = adj_by_sched.get((cid, sid_str, start_ms), ([], []))
            programme.metadata['channel_id'] = cid
            programme.metadata['prev_schedule_ids'] = prev_list
            programme.metadata['next_schedule_ids'] = next_list
            programme.metadata['prev_schedule_id'] = prev_list[-1][0] if prev_list else None
            programme.metadata['next_schedule_id'] = next_list[0][0] if next_list else None
            movies.append(programme)
        return sorted(movies, key=lambda p: p.end_time, reverse=True)

    def archive_series(self, channel_archive_days, min_duration_seconds=300):
        """Return finished archive series episodes from cached guide days without calling Magio.

        Filters out short spots, keeps any finished airing with a numeric ``episodeNo``,
        and attaches adjacent ``prev_schedule_id`` / ``next_schedule_id``
        values for HLS pre-roll/post-roll stitching.
        """
        if not channel_archive_days:
            return []
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        now_ms = now.replace(tzinfo=datetime.UTC).timestamp() * 1000
        min_duration_ms = max(0, int(min_duration_seconds)) * 1000
        with self._guide_lock:
            all_airings = [a for cached in self._epg_days.values() for a in cached[1]]

        adj_by_sched = self._build_adjacent_schedules(all_airings, channel_archive_days, now_ms)
        episodes, seen = [], set()
        for airing in all_airings:
            cid = str((airing.get('channel') or {}).get('id') or '')
            days = channel_archive_days.get(cid, 0)
            if days <= 0 or airing.get('scheduleId') is None:
                continue
            start_ms = airing.get('startTimeUTC', 0)
            end_ms = airing.get('endTimeUTC', 0)
            if not (now_ms - days * 86400 * 1000 < start_ms < end_ms <= now_ms):
                continue
            if end_ms - start_ms < min_duration_ms:
                continue
            identity = (airing.get('scheduleId'), start_ms)
            if identity in seen:
                continue
            seen.add(identity)
            programme = self._scheduled_programme(airing, now)
            pv = (airing.get('program') or {}).get('programValue') or {}
            if programme.episodeNo is None or (pv.get('seriesId') is None and pv.get('seasonNumber') is None):
                continue
            if not programme.metadata.get('series_name'):
                series_name, inferred_season = parse_season_number(programme.title)
                programme.metadata['series_name'] = series_name
                if programme.seasonNo is None:
                    programme.seasonNo = inferred_season
            sid_str = str(airing['scheduleId'])
            prev_list, next_list = adj_by_sched.get((cid, sid_str, start_ms), ([], []))
            programme.metadata['channel_id'] = cid
            programme.metadata['prev_schedule_ids'] = prev_list
            programme.metadata['next_schedule_ids'] = next_list
            programme.metadata['prev_schedule_id'] = prev_list[-1][0] if prev_list else None
            programme.metadata['next_schedule_id'] = next_list[0][0] if next_list else None
            episodes.append(programme)
        return sorted(episodes, key=lambda p: p.end_time, reverse=True)

    def channel_epg(self, channel_id, date_from, date_to):
        channel_id = str(channel_id)
        if not channel_id.isdecimal():
            raise ValueError('Invalid channel ID')
        self._login(max_wait=5)
        programmes, offset = [], 0
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        filter = (f'channel.id=in=({channel_id});endTime=ge={date_from:%Y-%m-%dT%H:%M:%S}.000Z'
                  f';startTime=le={date_to:%Y-%m-%dT%H:%M:%S}.999Z')
        for _ in range(32):
            response = self._get('https://skgo.magio.tv/v2/television/epg', max_wait=5,
                                 params={'filter': filter, 'limit': '100', 'offset': offset},
                                 headers=self._auth_headers())
            for item in response['items']:
                for airing in item['programs']:
                    if str(airing['channel']['id']) == channel_id:
                        programmes.append(self._scheduled_programme(airing, now))
            offset += len(response['items'])
            if not response['items'] or offset >= response['totalCount']:
                return sorted(programmes, key=lambda p: p.start_time)
        raise NetConnectionError('EPG pagination limit exceeded')

    def _scheduled_programme(self, airing, now):
        programme = self._programme_data(airing['program'])
        programme.start_time = datetime.datetime.fromtimestamp(airing['startTimeUTC'] / 1000, datetime.UTC).replace(tzinfo=None)
        programme.end_time = datetime.datetime.fromtimestamp(airing['endTimeUTC'] / 1000, datetime.UTC).replace(tzinfo=None)
        programme.duration = airing['duration']
        programme.is_replyable = now - datetime.timedelta(days=self.archive_days()) < programme.start_time < programme.end_time < now
        if airing.get('scheduleId') is not None:
            programme.metadata['schedule_id'] = str(airing['scheduleId'])
        return programme

    @staticmethod
    def _programme_data(pi):

        def safe_int(value, default=None):
            try:
                return int(value)
            except (ValueError, TypeError):
                return default

        programme = Programme()
        programme.id = pi['programId']
        programme.title = pi['title']
        programme.description = pi['description'] or ''

        pv = pi['programValue']
        if pv['episodeId'] is not None:
            programme.episodeNo = safe_int(pv['episodeId'])
        if pv['seasonNumber'] is not None:
            programme.seasonNo = safe_int(pv['seasonNumber'])
        if pv['creationYear'] is not None:
            programme.year = safe_int(pv['creationYear'])
        category = (pi.get('programCategory') or {}).get('mscname') or ''
        fiction = category.startswith('EPG_CATEGORIES_V2_ID.1')
        kids = category == 'MSEPGC_Kids' or category.startswith('EPG_CATEGORIES_V2_ID.5')
        kind = 'movie' if category == 'MSEPGC_MV' else 'episode' if (
            category == 'MSEPGC_Series' or
            (fiction or kids) and pv.get('seriesId') and programme.episodeNo is not None
        ) else 'movie' if fiction and programme.episodeNo is None else 'other'
        series_name, inferred_season = parse_season_number(programme.title) if kind == 'episode' else ('', None)
        if kind == 'episode' and programme.seasonNo is None:
            programme.seasonNo = inferred_season
        programme.metadata.update(media_type=kind, series_name=series_name,
                                  episode_title=pi.get('episodeTitle') or '', original_title=pi.get('originalTitle') or '')
        for i in pi['images']:
            programme.thumbnail = i
            break
        for i in pi['images']:
            if "_VERT" in i:
                programme.poster = i
                break
        for d in pi['programRole']['directors']:
            programme.directors.append(d['fullName'])
        for a in pi['programRole']['actors']:
            programme.actors.append(a['fullName'])
        if pi['programCategory'] is not None:
            for c in pi['programCategory']['subCategories']:
                programme.genres.append(c['desc'])

        return programme

    def archive_days(self):
        return self._archive_days

    def devices(self):
        # type: () -> List[MagioGoDevice]
        def make_device(i, is_this):
            device = MagioGoDevice()
            device.id = str(i['id'])
            device.name = i['name']
            device.expiration_time = self._strptime(i['verimatrixExpirationTime'], "%Y-%m-%dT%H:%M:%S.%fZ")
            device.is_this = is_this
            return device

        self._login()
        resp = self._get('https://skgo.magio.tv/home/listDevices', headers=self._auth_headers())

        devices = [make_device(i, False) for i in resp['items']]

        if resp['thisDevice']:
            devices.append(make_device(resp['thisDevice'], True))
        return devices

    def disconnect_device(self, device_id):
        # type: (str) -> None
        self._login()
        self._get('https://skgo.magio.tv/home/deleteDevice', params={'id': device_id}, headers=self._auth_headers())

    def recordings(self):
        # type: () -> List[MagioGoRecording]
        ret = []
        self._login()
        resp = self._get('https://skgo.magio.tv/v2/television/recordings',
                         params={'platform': 'go', 'planned': 'false'},
                         headers=self._auth_headers())
        for i in resp['items']:
            p = i['schedule']

            recording = MagioGoRecording()
            recording.id = str(i['id'])

            programme = self._programme_data(p['program'])
            programme.id = str(p['id'])
            programme.start_time = datetime.datetime.fromtimestamp(p['startTimeUTC'] / 1000)
            programme.end_time = datetime.datetime.fromtimestamp(p['endTimeUTC'] / 1000)
            programme.duration = p['duration']

            recording.programme = programme

            ret.append(recording)
        return ret

    def add_recording(self, schedule_id, channel_id):
        self._get('https://skgo.magio.tv/television/addProgramRecording',
                  params={'scheduleId': schedule_id, 'channelID': channel_id, 'type': 'SIMPLE', 'storage': 'go'},
                  headers=self._auth_headers())

    def delete_recording(self, recording_id):
        # type: (str) -> None
        self._login()
        self._get('https://skgo.magio.tv/television/deleteRecording',
                  params={'recordingIds': recording_id, 'storage': 'go'},
                  headers=self._auth_headers())

    def recording_stream_info(self, recording_id):
        # type: (str) -> StreamInfo
        self._login()

        resp = self._get('https://skgo.magio.tv/v2/television/stream-url',
                         params={'service': 'DVR', 'id': recording_id, 'prof': STREAM_PROFILE, 'ecid': '', 'drm': 'verimatrix'},
                         headers=self._auth_headers())

        si = StreamInfo()
        si.url = resp['url']
        si.manifest_type = 'mpd' if si.url.find('.mpd') > 0 else 'm3u'
        si.user_agent = UA
        si.live = False
        return si
