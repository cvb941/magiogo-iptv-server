import atexit
import datetime
import gzip
import mimetypes
import os
import sys
import time
import threading
from concurrent.futures import CancelledError
from pathlib import Path

import xmltv
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, Response, abort, redirect, render_template, request
from tqdm import tqdm

from dash_proxy import dash_proxy, init_session_cache, proxy_manifest, session_counts, _persist_sessions
from diagnostics import Diagnostics, utc_time
from magiogo import *
from parse_season_number import parse_season_number
from xtream import init_xtream
from ad_breaks import init_ad_breaks

app = Flask(__name__, static_url_path="/", static_folder="public")
diagnostics = Diagnostics()
app.extensions['diagnostics'] = diagnostics
app.register_blueprint(dash_proxy)

# Ensure public dir exists
Path("public").mkdir(exist_ok=True)

last_refresh = None
shutdown_started = threading.Event()


@app.route('/')
def index():
    return render_template("index.html", last_refresh=last_refresh)


@app.route('/health')
def health():
    return {'status': 'ok'}, 200, {'Cache-Control': 'no-store'}


@app.route('/status')
def status():
    snapshot = diagnostics.snapshot()
    counts, last, running = snapshot['counters'], snapshot['last'], snapshot['running']
    try:
        available = all(path.is_file() and path.stat().st_size for path in guide_files)
        modified = guide_files[-1].stat().st_mtime if available else None
    except OSError:
        available, modified = False, None
    age = max(0, int(time.time() - modified)) if modified is not None else None
    job = scheduler.get_job('guide-refresh')
    return {
        'since': snapshot['since'], 'uptime_seconds': snapshot['uptime_seconds'],
        'authentication': {
            **magio.authentication_status(), 'refreshing': 'auth' in running,
            'successes': counts['auth_successes'], 'failures': counts['auth_failures'],
            'last_failure': last.get('auth_failures'),
        },
        'guide': {
            'available': available, 'last_success': utc_time(modified), 'age_seconds': age,
            'stale': not available or age > refresh_hours * 3600, 'refreshing': 'guide' in running,
            'next_refresh': job.next_run_time.isoformat(timespec='seconds') if job and job.next_run_time else None,
            'successes': counts['guide_successes'], 'failures': counts['guide_failures'],
            'last_failure': last.get('guide_failures'),
        },
        'api': {
            'requests': counts['api_requests'], 'errors': counts['api_errors'],
            'rate_limits': counts['api_rate_limits'], 'last_error': last.get('api_errors'),
            'cooldown_seconds': max(0, int(magio._api_next_request - time.monotonic())),
        },
        'cdn': {'requests': counts['cdn_requests'], 'errors': counts['cdn_errors'], 'last_error': last.get('cdn_errors')},
        'sessions': {
            **session_counts(), 'restored': counts['sessions_restored'], 'created': counts['sessions_created'],
            'cache_hits': counts['session_cache_hits'], 'manifest_cache_hits': counts['manifest_cache_hits'],
            'invalidated': counts['sessions_invalidated'],
            'storage_errors': counts['cache_errors'], 'last_storage_error': last.get('cache_errors'),
        },
    }, 200, {'Cache-Control': 'no-store'}


@app.route('/channel/<channel_id>')
@app.route('/channel/<channel_id>.mpd')
def channel_redirect(channel_id):
    magio_iptv_server_public_url = os.environ.get('MAGIO_SERVER_PUBLIC_URL', "http://127.0.0.1:5000")
    return proxy_manifest(lambda: magio.channel_stream_info(channel_id), magio_iptv_server_public_url, channel_id)


@app.route('/magioPlaylist.m3u8')
def playlist():
    # Clients that only take a playlist URL (Jellyfin, Threadfin) pick the quality here for every channel.
    quality = request.args.get('quality', 'all')
    if quality not in ('all', 'best'):
        return {'error': 'invalid_quality', 'supported': ['all', 'best']}, 400
    if quality == 'all':
        return app.send_static_file('magioPlaylist.m3u8')
    try:
        lines = (Path(app.static_folder) / 'magioPlaylist.m3u8').read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        abort(404)
    body = ''.join(line + ('' if not line or line.startswith('#') else '?quality=best') + '\n' for line in lines)
    return Response(body, mimetype=mimetypes.guess_type('magioPlaylist.m3u8')[0])


@app.errorhandler(ApiCooldownError)
def api_cooldown(error):
    return {'error': 'upstream_unavailable', 'retry_after': error.retry_after}, 503, {
        'Retry-After': str(error.retry_after), 'Cache-Control': 'no-store',
    }


@app.errorhandler(404)
def page_not_found(e):
    # Redirect all to index page
    return redirect('/')


def gzip_file(file_path):
    with open(file_path, 'rb') as src, gzip.open(f'{file_path}.gz.tmp', 'wb') as dst:
        dst.writelines(src)
    os.replace(f'{file_path}.gz.tmp', f'{file_path}.gz')


def generate_m3u8(channels):
    magio_iptv_server_public_url = os.environ.get('MAGIO_SERVER_PUBLIC_URL', "http://127.0.0.1:5000")
    with open("public/magioPlaylist.m3u8.tmp", "w", encoding="utf-8") as text_file:
        text_file.write("#EXTM3U\n")
        for index, channel in enumerate(tqdm(channels, total=len(channels), desc="Generating .m3u8 playlist", unit="ch", file=sys.stdout), start=1):
            group = f' group-title="{channel.category}"' if channel.category else ''
            text_file.write(f'#EXTINF:-1 tvg-id="{channel.id}" tvg-chno="{index}" tvg-logo="{channel.logo}"{group},{channel.name}\n')
            # The .mpd extension lets M3U tuners such as Jellyfin's recognise DASH.
            text_file.write(f"{magio_iptv_server_public_url}/channel/{channel.id}.mpd\n")
    os.replace("public/magioPlaylist.m3u8.tmp", "public/magioPlaylist.m3u8")


def guide_past_days():
    # One setting covers catch-up, the guide cache and the XMLTV past days; Magio has nothing older to offer.
    return min(max(int(os.environ.get('MAGIO_GUIDE_PAST_DAYS', MAGIO_ARCHIVE_DAYS)), 0), MAGIO_ARCHIVE_DAYS)


def guide_range(now, past_days):
    return (now - datetime.timedelta(days=past_days),
            now + datetime.timedelta(days=int(os.environ.get('MAGIO_GUIDE_DAYS', 7))))


def generate_xmltv(channels):
    date_from, date_to = guide_range(datetime.datetime.now(), past_days)
    channel_ids = list(map(lambda c: c.id, channels))
    with tqdm(total=100, desc="Generating XMLTV guide", unit="pct", file=sys.stdout) as bar:
        last_progress = {'value': 0}

        def epg_progress(percent):
            percent = max(0, min(100, int(percent)))
            if percent <= last_progress['value']:
                return
            bar.update(percent - last_progress['value'])
            last_progress['value'] = percent

        epg = magio.epg(channel_ids, date_from, date_to, progress=epg_progress)
        epg_progress(100)
    with open("public/magioGuide.xmltv.tmp", "wb") as guide_file:
        writer = xmltv.Writer(
            date=datetime.datetime.now().strftime("%Y%m%d%H%M%S"),
            generator_info_name="MagioGoIPTVServer",
            generator_info_url="",
            source_info_name="Magio GO Guide",
            source_info_url="https://skgo.magio.tv/v2/television/epg")
        # Write channels
        for channel in channels:
            channel_dict = {'display-name': [(channel.name, u'sk')],
                            'icon': [{'src': channel.logo}],
                            'id': channel.id}
            writer.addChannel(channel_dict)
        # Write programmes
        for (channel_id, programmes) in epg.items():
            for programme in programmes:
                programme_dict = {
                    'category': [(genre, u'en') for genre in programme.genres],
                    'channel': channel_id,
                    'credits': {'producer': [producer for producer in programme.producers],
                                'actor': [actor for actor in programme.actors],
                                'writer': [writer for writer in programme.writers],
                                'director': [director for director in programme.directors]},
                    'date': str(programme.year),
                    'desc': [(programme.description,
                              u'')],
                    'icon': [{'src': programme.poster}, {'src': programme.thumbnail}],
                    'length': {'units': u'seconds', 'length': str(programme.duration)},
                    'start': programme.start_time.strftime("%Y%m%d%H%M%S"),
                    'stop': programme.end_time.strftime("%Y%m%d%H%M%S"),
                    'title': [(programme.title, u'')]}

                # Define episode info only if provided
                if programme.episodeNo is not None:
                    # Since seasonNo seems to be always null, try parsing the season from the title (e.g. Kosti X. = 10)
                    if programme.seasonNo is None:
                        (show_title_sans_season, programme.seasonNo) = parse_season_number(programme.title)
                        programme_dict['title'] = [(show_title_sans_season, u'')]

                    programme_dict['episode-num'] = [
                        (f'{(programme.seasonNo or 1) - 1} . {(programme.episodeNo or 1) - 1} . 0', u'xmltv_ns')]

                writer.addProgramme(programme_dict)

        writer.write(guide_file, True)
    os.replace("public/magioGuide.xmltv.tmp", "public/magioGuide.xmltv")
    # Gzip the guide file
    gzip_file("public/magioGuide.xmltv")


def refresh():
    try:
        with diagnostics.operation('guide'):
            print("Refreshing playlist and XMLTV guide in the background")
            channels = magio.channels()
            xtream.update_channels(channels)
            generate_m3u8(channels)
            generate_xmltv(channels)
            print("Refreshing finished!")
            global last_refresh
            last_refresh = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    except CancelledError:
        pass
    except Exception:
        app.logger.exception("Guide refresh failed; retrying in 5 minutes")
        scheduler.modify_job('guide-refresh', next_run_time=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5))


def shutdown():
    if shutdown_started.is_set():
        return
    shutdown_started.set()
    magio.stop()
    if scheduler.running:
        scheduler.shutdown(wait=False)
    with app.app_context():
        _persist_sessions(force=True)


device_type = os.environ.get('MAGIO_DEVICE_TYPE', "OTT_STB")
print(f"Device type configured to: {device_type}")
device_name = os.environ.get('MAGIO_DEVICE_NAME', "Magio IPTV Server")
print(f"Device name configured to: {device_name}")
app_version = os.environ.get('MAGIO_APP_VERSION') or None
past_days = guide_past_days()
print(f"Past guide and catch-up days configured to: {past_days}")

# Initial playlist and xmltv load
magio_username = os.environ.get('MAGIO_USERNAME')
magio_password = os.environ.get('MAGIO_PASSWORD')
missing_credentials = [name for name, value in (('MAGIO_USERNAME', magio_username), ('MAGIO_PASSWORD', magio_password)) if not value]
if missing_credentials:
    raise RuntimeError(f"Missing required environment variable(s): {', '.join(missing_credentials)}")

magio = MagioGo("./storage", magio_username, magio_password, device_type=device_type, device_name=device_name,
                app_version=app_version, archive_days=past_days)
magio.diagnostics = diagnostics
cache_context = [magio_username, device_type, device_name, STREAM_PROFILE]
xtream = init_xtream(app, magio, 'storage', cache_context)
init_ad_breaks(app, xtream, 'storage')
init_session_cache(app, 'storage/dash-sessions.json', cache_context)

# Start HTTP without waiting for Magio; only one refresh can run at a time.
refresh_hours = int(os.environ.get('MAGIO_GUIDE_REFRESH_HOURS', 12))
next_refresh = datetime.datetime.now(datetime.timezone.utc)
guide_files = [Path('public') / name for name in ('magioPlaylist.m3u8', 'magioGuide.xmltv', 'magioGuide.xmltv.gz')]
if all(path.is_file() and path.stat().st_size for path in guide_files):
    cached_refresh = min(next_refresh.timestamp(), *(path.stat().st_mtime for path in guide_files))
    last_refresh = datetime.datetime.fromtimestamp(cached_refresh).strftime("%d/%m/%Y %H:%M:%S")
    next_refresh = max(next_refresh, datetime.datetime.fromtimestamp(cached_refresh, datetime.timezone.utc)
                       + datetime.timedelta(hours=refresh_hours))
scheduler = BackgroundScheduler(timezone="UTC")
scheduler.add_job(refresh, 'interval', id='guide-refresh',
                  hours=refresh_hours, next_run_time=next_refresh,
                  max_instances=1, coalesce=True)
scheduler.start()
atexit.register(shutdown)
