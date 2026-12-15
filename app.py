import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import unicodedata
from difflib import SequenceMatcher
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, date, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, render_template, request, jsonify, redirect, url_for, send_from_directory, send_file, session, g, has_request_context

app = Flask(__name__)

# Static files are fingerprinted by modification time (?v=...), so a browser can
# keep them for a year and still pick up a new build the moment a file changes.
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 31536000


@app.after_request
def _compress_text_responses(resp):
    """gzip HTML/JSON/CSS/JS for clients that accept it. The pool page and the
    suggestion lists are tens of KB of repetitive markup, which matters over
    wifi or a reverse proxy."""
    try:
        if (resp.status_code < 200 or resp.status_code >= 300 or resp.direct_passthrough
                or 'Content-Encoding' in resp.headers
                or 'gzip' not in request.headers.get('Accept-Encoding', '').lower()):
            return resp
        ctype = (resp.mimetype or '')
        if not (ctype.startswith('text/') or ctype in ('application/json', 'application/javascript', 'image/svg+xml')):
            return resp
        data = resp.get_data()
        if len(data) < 1024:
            return resp
        import gzip
        resp.set_data(gzip.compress(data, compresslevel=5))
        resp.headers['Content-Encoding'] = 'gzip'
        resp.headers['Content-Length'] = str(len(resp.get_data()))
        resp.headers.add('Vary', 'Accept-Encoding')
    except Exception:
        pass
    return resp


@app.url_defaults
def _fingerprint_static(endpoint, values):
    if endpoint == 'static' and 'v' not in values and values.get('filename'):
        try:
            values['v'] = int(os.path.getmtime(os.path.join(app.static_folder, values['filename'])))
        except OSError:
            pass


@app.context_processor
def inject_shared_template_context():
    """Makes app_version available to every template via base.html, and
    derives active_tab from the request path so nav highlighting doesn't
    need to be set explicitly in every render_template() call."""
    path = request.path
    if path == '/':
        tab = 'dashboard'
    elif path.startswith('/pool'):
        tab = 'pool'
    elif path.startswith('/stats'):
        tab = 'stats'
    elif path.startswith('/schedule'):
        tab = 'schedule'
    elif path.startswith('/history'):
        tab = 'history'
    elif path.startswith('/system'):
        tab = 'system'
    elif path.startswith('/settings'):
        tab = 'settings'
    else:
        tab = None
    return {'app_version': APP_VERSION, 'active_tab': tab, 'dry_run_active': get_setting('dry_run', '0') == '1',
            'csrf_token': session.get('csrf_token', ''), 'auth_is_enabled': auth_enabled(),
            'theme_preference': get_setting('theme_preference', 'auto')}


# ---------------------------------------------------------------------------
# Auth and CSRF
#
# Single shared password, opt-in via the UNBINGE_PASSWORD environment
# variable. If it's unset, auth is fully disabled and the app behaves
# exactly as it always has - this is a deliberate default, not an
# oversight: shipping auth as suddenly-mandatory on upgrade would lock
# people out of their own install the moment they update, which is a worse
# outcome than staying open until someone deliberately turns it on.
#
# CSRF protection only matters once there's a session cookie to steal, so
# it's gated behind the same UNBINGE_PASSWORD check - an unauthenticated,
# fully-open install has no session for a forged request to ride on.
# ---------------------------------------------------------------------------

# Renamed from DRIPARR_PASSWORD when the app was rebranded to Unbinge - the
# old name is still read as a fallback so an existing deployment's
# compose file/.env keeps working unchanged until it's convenient to update.
AUTH_PASSWORD = os.environ.get('UNBINGE_PASSWORD', '') or os.environ.get('DRIPARR_PASSWORD', '')

AUTH_EXEMPT_PATHS = ('/login', '/logout', '/calendar.ics', '/health', '/static/', '/posters/')


def auth_enabled():
    return bool(AUTH_PASSWORD)


def is_exempt_path(path):
    return any(path == p or path.startswith(p) for p in AUTH_EXEMPT_PATHS)


@app.before_request
def _drop_stale_listings():
    """Anything that can change files drops the remembered folder listings."""
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        invalidate_scan_cache()


@app.before_request
def _ensure_csrf_token():
    """Every session gets a CSRF token as soon as it exists, including
    before login - the login form itself needs a valid token, and
    generating one only after authenticating would be a chicken-and-egg
    problem."""
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_hex(16)


@app.before_request
def _enforce_auth_and_csrf():
    if not auth_enabled() or is_exempt_path(request.path):
        return None

    if not session.get('authenticated'):
        if request.path.startswith('/api/'):
            return jsonify({"status": "error", "message": "Authentication required."}), 401
        return redirect(url_for('login_page', next=request.path))

    if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        submitted = request.form.get('csrf_token') or request.headers.get('X-CSRFToken')
        if not submitted or not secrets.compare_digest(submitted, session.get('csrf_token', '')):
            log.warning("Rejected request to %s: missing or invalid CSRF token.", request.path)
            if request.path.startswith('/api/'):
                return jsonify({"status": "error", "message": "Invalid or missing CSRF token."}), 403
            return "Invalid or missing CSRF token. Go back and try again.", 403
    return None


@app.route('/login', methods=['GET', 'POST'])
def login_page():
    if not auth_enabled():
        return redirect(url_for('index'))

    error = None
    if request.method == 'POST':
        submitted_password = request.form.get('password', '')
        submitted_csrf = request.form.get('csrf_token', '')
        if not secrets.compare_digest(submitted_csrf, session.get('csrf_token', '')):
            error = "Your session expired - try again."
        elif secrets.compare_digest(submitted_password, AUTH_PASSWORD):
            session['authenticated'] = True
            session['csrf_token'] = secrets.token_hex(16)  # rotate on login
            next_path = request.args.get('next') or url_for('index')
            if not next_path.startswith('/'):  # never redirect off-site
                next_path = url_for('index')
            return redirect(next_path)
        else:
            error = "Incorrect password."

    return render_template('login.html', error=error)


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return redirect(url_for('login_page'))


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("unbinge")

# ---------------------------------------------------------------------------
# Config (all container-side paths; comes from docker-compose environment)
# ---------------------------------------------------------------------------
DB_FILE = os.environ.get('DB_PATH', '/config/drip_schedule.db')
POSTERS_DIR = os.path.join(os.path.dirname(DB_FILE), 'posters')


def _get_or_create_secret_key():
    """Flask needs a stable SECRET_KEY to sign session cookies. Generating a
    new one on every startup would silently log everyone out on every
    restart - this persists it in the settings table (bootstrapped directly
    here, ahead of init_db's own schema setup, since login has to work even
    before the rest of the app has finished initializing) the same way
    other durable app state lives there.

    Returns a fixed dummy key under UNBINGE_TESTING rather than touching
    disk at all - this runs at import time, before any test fixture has a
    chance to redirect DB_FILE to an isolated temp path, so without this
    guard every pytest collection would write a secret_key row into the
    REAL production database at whatever DB_PATH the container was started
    with. The same class of mistake _should_start_background_work() already
    exists to prevent, just at import time instead of at the bottom of the
    module."""
    if os.environ.get('UNBINGE_TESTING') == '1':
        return 'test-secret-key-not-for-production'

    os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);")
    row = conn.execute("SELECT value FROM settings WHERE key = 'secret_key'").fetchone()
    if row and row['value']:
        key = row['value']
    else:
        key = secrets.token_hex(32)
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('secret_key', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key,)
        )
        conn.commit()
    conn.close()
    return key


app.secret_key = _get_or_create_secret_key()
POOL_DIR = os.environ.get('POOL_DIR', '/media/A/TV100')
VAULT_DIR = os.environ.get('VAULT_DIR', '/media/vault')
PLEX_BASE_DIR = os.environ.get('PLEX_BASE_DIR', '/media/private_tv')
# Optional second pool for animated shows. Animated shows are promoted from it
# and returned to it; everything else uses POOL_DIR. Leave unset to use one pool.
ANIMATION_POOL_DIR = os.environ.get('ANIMATION_POOL_DIR', '').strip()

PLEX_URL = os.environ.get('PLEX_URL')
PLEX_TOKEN = os.environ.get('PLEX_TOKEN')
PLEX_LIBRARY_ID = os.environ.get('PLEX_LIBRARY_ID')

TABLE_NAME = 'shows'
HISTORY_TABLE = 'drip_history'
SETTINGS_TABLE = 'settings'
DRIPPED_TABLE = 'dripped_episodes'
JOB_RUNS_TABLE = 'job_runs'
DRIP_MOVES_TABLE = 'drip_moves'
EXCLUDED_TABLE = 'excluded_episodes'
QUEUE_TABLE = 'show_queue'
POOL_TVDB_CACHE_TABLE = 'pool_tvdb_cache'
POOL_MARKS_TABLE = 'pool_marks'
TVDB_GENRE_CACHE_TABLE = 'tvdb_genre_cache'
SUGGESTION_FEEDBACK_TABLE = 'suggestion_feedback'
TVDB_PROFILE_CACHE_TABLE = 'tvdb_profile_cache'
WATCH_STATE_TABLE = 'watch_state'
UP_NEXT_TABLE = 'up_next'
UP_NEXT_SLOTS_TABLE = 'up_next_slots'
TVDB_SERIES_CACHE_TABLE = 'tvdb_series_cache'
TVDB_SERIES_CACHE_MAX_AGE_HOURS = 12

# Season 0 is the specials folder. Specials are deliberately never dripped:
# they're skipped when choosing the next batch AND ignored when deciding
# whether the vault still has anything left, so their presence can't stall a
# show in "active" forever. They stay in the vault and rejoin the show when it
# graduates back to the pool, so nothing is lost - they just don't get a slot.
SPECIALS_SEASON = 0

SCHEMA_VERSION = 24

SCHEDULER_JOB_ID = 'daily_drip_check'
DIGEST_JOB_ID = 'daily_digest'
WEEKLY_DIGEST_JOB_ID = 'weekly_digest'
_scheduler_holder = {'scheduler': None}

APP_VERSION = '0.2.0'


def _resolve_timezone():
    """Resolves the timezone Unbinge schedules against.

    Previously everything used naive local time, which inside a container is
    UTC unless TZ is set - so a drip configured for 03:00 actually fired at
    04:00 for anyone on BST, and weekday boundaries drifted twice a year.
    Now the zone is explicit: TZ from the environment, falling back to UTC
    with a warning rather than silently guessing."""
    name = (os.environ.get('TZ') or '').strip()
    if not name:
        log.warning(
            "TZ is not set - scheduling against UTC. Set TZ (e.g. TZ=Europe/London) "
            "in docker-compose so release days and drip times match your local clock."
        )
        return ZoneInfo('UTC')
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("TZ='%s' is not a recognised timezone - falling back to UTC.", name)
        return ZoneInfo('UTC')


LOCAL_TZ = _resolve_timezone()


def now_local():
    """Current time in the configured zone. Every scheduling decision and
    every stored timestamp goes through this, so the app agrees with itself
    regardless of what the container's clock is set to."""
    return datetime.now(LOCAL_TZ)


def today_local():
    return now_local().date()

# This dict used to carry every key twice ("0" alongside 0) as a
# workaround for template code that might index it with either type. Turns
# out neither index.html nor edit.html - the only two templates it was ever
# passed to - reference it at all; both hardcode their own day-name tuples
# directly, and nothing in app.py indexes it either. It was dead weight
# solving a problem for a variable nothing reads. Removed outright.

# Matches "S01E02", "s1e2", etc. anywhere in a filename.
# Three formats supported. Each returns every (season, episode) tag a
# filename covers - a plain "S01E01" covers one; "S01E01E02" or "S01E01-E02"
# cover two; "1x02" and "1x02x03" are the x-format equivalents.
#
# _SXXE_RUN_RE finds a season marker followed by a RUN of one or more E-tags,
# captured as one blob (group 2) so repeated or dash/dot-separated E-tags are
# all captured together rather than only the first. _EPISODE_TOKEN_RE then
# pulls the individual episode numbers out of that blob.
_SXXE_RUN_RE = re.compile(r'[Ss](\d{1,2})((?:[\.\-_ ]?[Ee]\d{1,3})+)')
_EPISODE_TOKEN_RE = re.compile(r'[Ee](\d{1,3})')

# x-format: season and episode numbers on either side of a bare "x", e.g.
# "1x02" or the multi-episode "1x02x03". The lookbehind/lookahead stop the
# season number from being a substring of a longer digit run - this is what
# keeps it from firing on resolution tags like "1280x720" or "1920x1080":
# every valid start position inside those has a digit immediately before it,
# which the lookbehind excludes. Requiring 2-3 digits per episode (not 1)
# also rules out aspect ratios like "16x9".
_XFORMAT_RUN_RE = re.compile(r'(?<!\d)(\d{1,2})((?:[xX]\d{2,3})+)(?!\d)')
_XFORMAT_TOKEN_RE = re.compile(r'[xX](\d{2,3})')


def extract_episode_tags(filename):
    """Returns every (season, episode) tuple filename covers, or [] if none
    of the supported formats match.

    Replaces the old EPISODE_RE, which used .search() and so only ever read
    the FIRST SxxExx tag in a name - "S01E01E02.mkv" registered as E01 only,
    and E02 was silently unreachable. "1x02" and "S01.E02" weren't recognised
    at all."""
    m = _SXXE_RUN_RE.search(filename)
    if m:
        season = int(m.group(1))
        episodes = [int(e) for e in _EPISODE_TOKEN_RE.findall(m.group(2))]
        return [(season, e) for e in episodes]

    m = _XFORMAT_RUN_RE.search(filename)
    if m:
        season = int(m.group(1))
        episodes = [int(e) for e in _XFORMAT_TOKEN_RE.findall(m.group(2))]
        return [(season, e) for e in episodes]

    return []


# ---------------------------------------------------------------------------
# DB setup / migration
# ---------------------------------------------------------------------------
_wal_ready = set()


def get_db():
    """Establishes connection to SQLite database. A busy timeout is set so
    that brief lock contention (the background scheduler and a web request
    touching the DB at the same moment) waits and retries instead of
    immediately raising 'database is locked'."""
    os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = sqlite3.Row
    # WAL lets the background scheduler write while a web request reads,
    # instead of the two serialising behind the busy timeout. synchronous
    # NORMAL is the standard companion setting: still crash-safe under WAL,
    # without an fsync on every single commit.
    #
    # These are the first writes the app makes, so a permissions problem on
    # the mounted config directory surfaces here. Reporting it as a WAL error
    # points at the wrong thing entirely, hence the explicit message.
    try:
        # journal_mode=WAL is stored in the database file, so it only needs
        # setting once per file; re-asserting it on every connection (dozens
        # per page) is wasted work, especially on a network or Windows mount.
        if DB_FILE not in _wal_ready:
            conn.execute("PRAGMA journal_mode=WAL;")
            _wal_ready.add(DB_FILE)
        conn.execute("PRAGMA synchronous=NORMAL;")
    except sqlite3.OperationalError as e:
        conn.close()
        raise RuntimeError(
            f"Cannot write to the Unbinge database at {DB_FILE} ({e}). "
            f"This is almost always a permissions problem on the mounted config "
            f"directory rather than a database fault - check that the user the "
            f"container runs as can write to {os.path.dirname(DB_FILE)}."
        ) from e
    return conn


def init_db():
    """Creates the shows table if missing, migrates a legacy table if found,
    and adds any columns that older versions of the DB don't have yet.
    This makes the schema self-healing instead of relying on guessing
    which of several tables holds the real data."""
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?;", (TABLE_NAME,))
    have_shows = cursor.fetchone() is not None

    if not have_shows:
        # One-time migration path for older installs that only had the
        # legacy 'release_schedule' table.
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='release_schedule';")
        legacy = cursor.fetchone()
        if legacy:
            log.info("Migrating legacy 'release_schedule' table to '%s'.", TABLE_NAME)
            cursor.execute(f"ALTER TABLE release_schedule RENAME TO {TABLE_NAME};")
        else:
            cursor.execute(f"""
                CREATE TABLE {TABLE_NAME} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    show_name TEXT NOT NULL,
                    vault_path TEXT NOT NULL,
                    plex_path TEXT NOT NULL,
                    release_day INTEGER NOT NULL,
                    release_days TEXT,
                    current_season INTEGER NOT NULL DEFAULT 1,
                    current_episode INTEGER NOT NULL DEFAULT 0,
                    episodes_per_drop INTEGER NOT NULL DEFAULT 1,
                    completed_at TEXT,
                    last_run_date TEXT,
                    paused INTEGER NOT NULL DEFAULT 0,
                    poster_url TEXT
                );
            """)
        conn.commit()

    # Add any columns missing from older schemas.
    cursor.execute(f"PRAGMA table_info({TABLE_NAME});")
    existing_cols = {row['name'] for row in cursor.fetchall()}

    if 'completed_at' not in existing_cols:
        cursor.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN completed_at TEXT;")
        log.info("Added missing 'completed_at' column.")
    if 'last_run_date' not in existing_cols:
        cursor.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN last_run_date TEXT;")
        log.info("Added missing 'last_run_date' column.")
    if 'release_days' not in existing_cols:
        cursor.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN release_days TEXT;")
        log.info("Added missing 'release_days' column.")
        # Backfill from the old single-day column so existing shows keep working.
        cursor.execute(f"SELECT id, release_day FROM {TABLE_NAME}")
        for row in cursor.fetchall():
            cursor.execute(
                f"UPDATE {TABLE_NAME} SET release_days = ? WHERE id = ?",
                (str(row['release_day']), row['id'])
            )
    if 'paused' not in existing_cols:
        cursor.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN paused INTEGER NOT NULL DEFAULT 0;")
        log.info("Added missing 'paused' column.")
    if 'poster_url' not in existing_cols:
        cursor.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN poster_url TEXT;")
        log.info("Added missing 'poster_url' column.")

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {HISTORY_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            show_id INTEGER,
            show_name TEXT NOT NULL,
            action TEXT NOT NULL,
            detail TEXT,
            occurred_at TEXT NOT NULL
        );
    """)

    # History is read ordered by time and filtered by show; at seven rows this
    # is irrelevant, at seven thousand it isn't.
    cursor.execute(
        f"CREATE INDEX IF NOT EXISTS idx_history_occurred_at ON {HISTORY_TABLE}(occurred_at DESC);"
    )
    cursor.execute(
        f"CREATE INDEX IF NOT EXISTS idx_history_show_id ON {HISTORY_TABLE}(show_id);"
    )

    # The authoritative record of what has actually been dripped.
    # Replaces the single (current_season, current_episode) pointer, which
    # could only express "everything up to here" and so made any episode
    # arriving below that point permanently invisible.
    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {DRIPPED_TABLE} (
            show_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            dripped_at TEXT NOT NULL,
            PRIMARY KEY (show_id, season, episode)
        );
    """)
    cursor.execute(
        f"CREATE INDEX IF NOT EXISTS idx_dripped_show ON {DRIPPED_TABLE}(show_id);"
    )

    cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {SETTINGS_TABLE} (
            key TEXT PRIMARY KEY,
            value TEXT
        );
    """)
    defaults = {
        'drip_hour': '3',
        'drip_minute': '0',
        'webhook_url': os.environ.get('WEBHOOK_URL', ''),
        'last_job_run': '',
        'discord_webhook_url': os.environ.get('DISCORD_SCHEDULE_WEBHOOK_URL', ''),
        'schedule_message_id': '',
        'dry_run': '0',
        'tvdb_api_key': os.environ.get('TVDB_API_KEY', ''),
        'tvdb_pin': os.environ.get('TVDB_PIN', ''),
        'tvdb_token': '',
        'tvdb_token_expires': '',
        'sonarr_url': os.environ.get('SONARR_URL', ''),
        'sonarr_api_key': os.environ.get('SONARR_API_KEY', ''),
        'notify_on_drip': '1',
        'notify_on_failure': '1',
        'notify_on_missed_run': '1',
        'cooldown_grace_days': '7',
        'auto_queue_enabled': '1',
        'sonarr_sync_paths': '1',
        'sonarr_target': 'plex',
        'sonarr_path_map': '',
        'digest_enabled': '0',
        'digest_hour': '8',
        'weekly_digest_enabled': '1',
        'weekly_digest_hour': '9',
        'digest_minute': '0',
        'auto_backup_enabled': '1',
        'backup_retention_count': '7',
        'last_auto_backup': '',
        'theme_preference': 'auto',
    }
    for k, v in defaults.items():
        cursor.execute(f"INSERT OR IGNORE INTO {SETTINGS_TABLE} (key, value) VALUES (?, ?)", (k, v))

    conn.commit()
    run_migrations(conn)
    conn.close()


def get_setting(key, default=''):
    # Inside a web request the same setting is often read many times (the TVDB
    # key once per pool folder, for instance), so each value is remembered for
    # the length of the request. Background jobs have no request and always
    # read fresh; set_setting clears the memo.
    memo = None
    if has_request_context():
        memo = g.__dict__.setdefault('_settings_memo', {})
        memo_key = (DB_FILE, key)
        if memo_key in memo:
            value = memo[memo_key]
            return default if value is None else value
    conn = get_db()
    row = conn.execute(f"SELECT value FROM {SETTINGS_TABLE} WHERE key = ?", (key,)).fetchone()
    conn.close()
    value = None if (row is None or row['value'] is None) else row['value']
    if memo is not None:
        memo[memo_key] = value
    return default if value is None else value


def set_setting(key, value):
    conn = get_db()
    conn.execute(
        f"INSERT INTO {SETTINGS_TABLE} (key, value) VALUES (?, ?) "
        f"ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value))
    )
    conn.commit()
    conn.close()
    if has_request_context():
        g.__dict__.pop('_settings_memo', None)


def log_history(conn, show_id, show_name, action, detail=''):
    cursor = conn.execute(
        f"INSERT INTO {HISTORY_TABLE} (show_id, show_name, action, detail, occurred_at) VALUES (?, ?, ?, ?, ?)",
        (show_id, show_name, action, detail, now_local().isoformat())
    )
    return cursor.lastrowid


def load_history(limit=100, offset=0, show_name=None, action=None, text=None, days=None):
    """Previously hardcoded to the latest 200 rows with no way to
    filter or page through older entries. Filtering by show reuses the same
    text the dashboard's filter box already accepts, for consistency."""
    conn = get_db()
    where, params = [], []
    if show_name:
        where.append("show_name LIKE ?")
        params.append(f"%{show_name}%")
    if action:
        where.append("action = ?")
        params.append(action)
    if days:
        where.append("occurred_at >= ?")
        params.append((now_local() - timedelta(days=days)).isoformat())
    if text:
        where.append("(detail LIKE ? OR show_name LIKE ?)")
        params.extend([f"%{text}%", f"%{text}%"])
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    total = conn.execute(
        f"SELECT COUNT(*) FROM {HISTORY_TABLE} {clause}", params
    ).fetchone()[0]

    rows = conn.execute(
        f"SELECT * FROM {HISTORY_TABLE} {clause} ORDER BY occurred_at DESC LIMIT ? OFFSET ?",
        params + [limit, offset]
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows], total


def send_notification(event, message, extra=None, poster_url=None):
    """Fires a generic JSON webhook. Works with Discord, Slack, ntfy, or any
    custom listener - sends the message under several common keys so it's
    usable without picking one specific product. Never lets a notification
    failure interrupt the file-moving logic that already succeeded.

    Gated by event category against three settings (matching Sonarr's
    on-grab / on-import / on-health-issue split): normal drip activity,
    failures, and missed-run warnings can each be silenced independently,
    so routine "it dripped" noise can be turned off while keeping the
    alerts that actually need attention.

    poster_url, if given and the target is recognizably a Discord webhook,
    is attached as an embed thumbnail - Discord is the one target here that
    understands rich embeds, so this only activates for Discord specifically
    rather than trying to guess a generic shape every webhook might accept."""
    category_setting = {
        'dripped': 'notify_on_drip', 'cooldown': 'notify_on_drip',
        'graduated': 'notify_on_drip', 'promoted': 'notify_on_drip',
        'failure': 'notify_on_failure', 'missed_run': 'notify_on_missed_run',
    }.get(event)
    if category_setting and get_setting(category_setting, '1') != '1':
        return

    url = get_setting('webhook_url', '').strip()
    if not url:
        return
    payload = {
        'event': event,
        'message': message,
        'text': message,      # Slack-style
        'content': message,   # Discord-style
    }
    if poster_url and parse_discord_webhook(url):
        # A plain 'content' message is still sent alongside the embed, so
        # the notification degrades gracefully if the embed itself fails to
        # render for any reason (e.g. Discord can't fetch the thumbnail URL).
        payload['embeds'] = [{'thumbnail': {'url': poster_url}}]
    if extra:
        payload.update(extra)
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        log.warning("Notification webhook failed (non-fatal): %s", e)


DIGEST_ACTION_EMOJI = {
    'dripped': '📺', 'failed': '⚠️', 'cooldown': '⏳', 'graduated': '🎉',
    'promoted': '▶️', 'resumed': '▶️', 'paused': '⏸️',
}


def build_digest_message():
    """One daily summary instead of a ping per event: everything that
    happened in the last 24h (grouped by kind, with a failure count called
    out up front since that's the one thing worth noticing at a glance),
    plus what's scheduled to drip later today. Returns None when there is
    nothing to report, so an empty digest is never sent on a quiet day."""
    since = (now_local() - timedelta(hours=24)).isoformat()
    with closing(get_db()) as conn:
        rows = conn.execute(
            f"SELECT action, show_name, detail, occurred_at FROM {HISTORY_TABLE} "
            f"WHERE occurred_at >= ? ORDER BY occurred_at ASC",
            (since,),
        ).fetchall()
    events = [dict(r) for r in rows]

    today = today_local()
    todays_events = [
        ev for ev in project_schedule(weeks_ahead=1) if ev['date'] == today
    ]

    if not events and not todays_events:
        return None

    lines = []
    failures = [e for e in events if e['action'] == 'failed']
    if failures:
        lines.append(f"⚠️ {len(failures)} failure(s) in the last 24h — check history for details.")

    if events:
        lines.append("")
        lines.append("last 24h:")
        for ev in events:
            emoji = DIGEST_ACTION_EMOJI.get(ev['action'], '•')
            lines.append(f"{emoji} {ev['show_name']} — {ev['action']}{': ' + ev['detail'] if ev['detail'] else ''}")

    if todays_events:
        lines.append("")
        lines.append("later today:")
        for ev in todays_events:
            emoji = DISCORD_ACTION_EMOJI.get(ev['action'], '•')
            lines.append(f"{emoji} {ev['show_name']} — {ev['detail']}")

    header = f"daily digest — {len(events)} event(s) in the last 24h" + (f", {len(failures)} failure(s)" if failures else "")
    return header + "\n" + "\n".join(lines)


def run_digest_job():
    try:
        message = build_digest_message()
        if message is None:
            log.info("Daily digest skipped - nothing to report.")
            return
        send_notification('digest', message)
        log.info("Daily digest sent.")
    except Exception as e:
        log.error("Daily digest failed: %s", e)


def build_weekly_digest(today=None):
    """The Sunday summary: what dripped this week, what is ending and what could follow. Returns None when
    there is nothing at all to say (a quiet install never gets an empty post)."""
    today = today or today_local()
    since = (now_local() - timedelta(days=7)).isoformat()
    lines = []
    with closing(get_db()) as conn:
        names = {r['id']: r['show_name'] for r in conn.execute(f"SELECT id, show_name FROM {TABLE_NAME}").fetchall()}
        dripped = conn.execute(
            f"SELECT show_id, COUNT(*) n FROM {DRIPPED_TABLE} WHERE dripped_at >= ? GROUP BY show_id", (since,)).fetchall()
        failures = conn.execute(
            f"SELECT COUNT(*) n FROM {HISTORY_TABLE} WHERE action = 'failed' AND occurred_at >= ?", (since,)).fetchone()['n']

    def per_show(rows):
        return ', '.join(f"{names[r['show_id']]} ×{r['n']}" for r in sorted(rows, key=lambda r: -r['n']) if r['show_id'] in names)

    if dripped:
        lines.append(f"📺 dripped: {sum(r['n'] for r in dripped)} episode(s) — {per_show(dripped)}")
    if failures:
        lines.append(f"⚠️ {failures} failure(s) this week — check history.")

    ending = shows_ending_without_successor(days=14)
    if ending:
        lines.append("")
        lines.append("ending soon with nothing queued:")
        for e in ending:
            when = 'finished, cooling down' if e['state'] == 'finished' else f"ends {e['ends']}"
            pick = ''
            try:
                recs = get_recommendations_for_show(e['id']).get('recommendations') or []
                if recs:
                    pick = ' → try ' + ', '.join(r['name'] for r in recs[:2])
            except Exception as ex:
                log.warning("Digest suggestions unavailable for '%s': %s", e['name'], ex)
            lines.append(f"• {e['name']} ({when}){pick}")
    with closing(get_db()) as conn:
        queued = conn.execute(f"SELECT show_name FROM {QUEUE_TABLE} WHERE triggered_at IS NULL ORDER BY show_name COLLATE NOCASE").fetchall()
    if queued:
        lines.append("")
        lines.append("queued: " + ', '.join(r['show_name'] for r in queued[:8]) + (f" +{len(queued) - 8} more" if len(queued) > 8 else ''))

    if not lines:
        return None
    return f"weekly digest — week to {today.strftime('%a %-d %b')}\n" + "\n".join(lines)


def run_weekly_digest_job():
    try:
        message = build_weekly_digest()
        if message is None:
            log.info("Weekly digest skipped - nothing to report.")
            return
        send_notification('digest', message)
        log.info("Weekly digest sent.")
    except Exception as e:
        log.error("Weekly digest failed: %s", e)


DISCORD_ACTION_EMOJI = {'drip': '📺', 'cooldown': '⏳', 'graduate': '🎉'}


TVDB_BASE_URL = 'https://api4.thetvdb.com/v4'


# When TVDB can't be reached, every page that wants a poster or genre would
# wait out the full timeout once per show, over and over. After a connection
# failure TVDB is left alone for a minute, so those lookups fail at once and
# the page loads with what is already cached.
TVDB_BACKOFF_SECONDS = 60
_tvdb_down_until = [0.0]


def _tvdb_call(fn, *args, **kwargs):
    if time.monotonic() < _tvdb_down_until[0]:
        raise requests.ConnectionError("TVDB was unreachable a moment ago - not trying again yet")
    try:
        return fn(*args, **kwargs)
    except (requests.ConnectionError, requests.Timeout):
        _tvdb_down_until[0] = time.monotonic() + TVDB_BACKOFF_SECONDS
        raise


def _tvdb_get(url, **kwargs):
    return _tvdb_call(requests.get, url, **kwargs)


def tvdb_get_token(override_api_key=None, override_pin=None):
    """Logs in to TVDB v4 and returns a bearer token, reusing a cached one
    if it hasn't expired. Tokens are valid ~1 month per TVDB's docs; cached
    in settings with a conservative 25-day expiry so a stale token is
    refreshed well before it would actually fail.

    override_api_key/override_pin let a caller test credentials that
    haven't been saved yet (used by /api/test-tvdb, so "Test Connection"
    checks what's actually typed in the form rather than silently testing
    whatever was last saved - the two can differ if Save wasn't clicked
    first, and testing the wrong one gave a confusing false failure with
    no log output to explain it).

    IMPORTANT: this sandbox has no network access, so this function has
    never been executed against the real TVDB API. The request/response
    shape is written from TVDB's published v4 documentation and several
    third-party client libraries, not from a live test. If login fails,
    check the container logs for the raw response TVDB actually returned -
    that's the fastest way to spot a field-name mismatch."""
    testing_explicit_creds = override_api_key is not None
    api_key = (override_api_key if testing_explicit_creds else get_setting('tvdb_api_key', '')).strip()
    if not api_key:
        log.warning("TVDB login skipped: no API key configured.")
        return None, "No TVDB API key configured."

    if not testing_explicit_creds:
        cached_token = get_setting('tvdb_token', '').strip()
        expires_str = get_setting('tvdb_token_expires', '').strip()
        if cached_token and expires_str:
            try:
                if now_local() < datetime.fromisoformat(expires_str):
                    return cached_token, None
            except ValueError:
                pass

    payload = {'apikey': api_key}
    pin = (override_pin if testing_explicit_creds else get_setting('tvdb_pin', '')).strip()
    if pin:
        payload['pin'] = pin

    try:
        resp = _tvdb_call(requests.post, f'{TVDB_BASE_URL}/login', json=payload, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        token = data.get('data', {}).get('token') or data.get('token')
        if not token:
            log.error("TVDB login succeeded but no token found in response: %s", data)
            return None, "TVDB login response didn't contain a token - see logs for the raw response."
    except requests.RequestException as e:
        log.error("TVDB login failed: %s", e)
        return None, f"TVDB login failed: {e}"
    except ValueError as e:
        log.error("TVDB login returned non-JSON response: %s", e)
        return None, "TVDB login returned an unexpected response - see logs."

    if not testing_explicit_creds:
        set_setting('tvdb_token', token)
        set_setting('tvdb_token_expires', (now_local() + timedelta(days=25)).isoformat())
    return token, None


def tvdb_search_series(query):
    """Searches TVDB for TV series matching query. Returns
    (results: list[{'tvdb_id', 'name', 'year', 'image_url', 'overview'}], error: str|None).

    Field names are defensive - TVDB's /search endpoint has changed field
    naming between versions in third-party reports (id vs tvdb_id, image
    vs image_url), so several plausible keys are checked for each field
    rather than assuming one."""
    token, err = tvdb_get_token()
    if not token:
        return [], err

    try:
        resp = _tvdb_get(
            f'{TVDB_BASE_URL}/search',
            params={'query': query, 'type': 'series'},
            headers={'Authorization': f'Bearer {token}'},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        log.error("TVDB search failed for '%s': %s", query, e)
        return [], f"TVDB search failed: {e}"
    except ValueError:
        return [], "TVDB search returned an unexpected response - see logs."

    raw_results = data.get('data', [])
    results = []
    for r in raw_results:
        tvdb_id = r.get('tvdb_id') or r.get('id')
        if isinstance(tvdb_id, str):
            # Some TVDB responses prefix ids like "series-12345".
            tvdb_id = tvdb_id.split('-')[-1]
        try:
            tvdb_id = int(tvdb_id)
        except (TypeError, ValueError):
            continue
        results.append({
            'tvdb_id': tvdb_id,
            'name': r.get('name') or r.get('translations', {}).get('eng', 'Unknown'),
            'year': r.get('year', ''),
            'image_url': r.get('image_url') or r.get('image', ''),
            'overview': (r.get('overview') or '')[:200],
        })
    return results, None


def cache_poster_locally(show_id, remote_url):
    """Downloads a poster once to POSTERS_DIR and returns a local URL path
    to serve it from, instead of storing TVDB's hotlink URL directly.

    Without this, every dashboard/schedule page load depends on TVDB's CDN
    being reachable and willing to serve hotlinked images indefinitely - if
    they ever change the CDN path, add hotlink protection, or rate-limit
    (some image CDNs do), every poster in the app breaks at once with no
    warning. Downloading once and serving locally means a TVDB outage or
    policy change after the fact doesn't touch anything already linked.

    Returns the local URL path (e.g. '/posters/42.jpg') on success, or the
    original remote_url unchanged if the download fails - a poster that
    still hotlinks is better than no poster at all."""
    if not remote_url:
        return remote_url
    try:
        os.makedirs(POSTERS_DIR, exist_ok=True)
        resp = requests.get(remote_url, timeout=20, stream=True)
        resp.raise_for_status()

        ext = os.path.splitext(remote_url.split('?')[0])[1] or '.jpg'
        if len(ext) > 5:  # sanity check against a malformed/absurd extension
            ext = '.jpg'
        filename = f"{show_id}{ext}"
        dest = os.path.join(POSTERS_DIR, filename)

        tmp_dest = dest + '.partial'
        with open(tmp_dest, 'wb') as f:
            for chunk in resp.iter_content(chunk_size=65536):
                f.write(chunk)
        os.replace(tmp_dest, dest)

        return f'/posters/{filename}'
    except (requests.RequestException, OSError) as e:
        log.warning("Could not cache poster locally for show %s (using hotlink instead): %s", show_id, e)
        return remote_url


def delete_cached_poster(poster_url):
    """Removes a locally-cached poster file when a show is unlinked, deleted,
    or re-linked to a different TVDB match, so POSTERS_DIR doesn't
    accumulate orphaned images forever."""
    if not poster_url or not poster_url.startswith('/posters/'):
        return  # not a local file (never cached, or download failed and it's still a hotlink)
    filename = os.path.basename(poster_url)
    path = os.path.join(POSTERS_DIR, filename)
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError as e:
        log.warning("Could not remove cached poster %s: %s", path, e)


def tvdb_get_series_details(tvdb_id):
    """Fetches poster + season/episode totals for a specific TVDB series id.
    Returns (details: dict|None, error: str|None) where details is
    {'poster_url', 'name', 'season_episode_counts': {season: count}}."""
    token, err = tvdb_get_token()
    if not token:
        return None, err

    try:
        resp = _tvdb_get(
            f'{TVDB_BASE_URL}/series/{tvdb_id}/extended',
            headers={'Authorization': f'Bearer {token}'},
            timeout=15,
        )
        resp.raise_for_status()
        series = resp.json().get('data', {})
    except requests.RequestException as e:
        log.error("TVDB series fetch failed for id %s: %s", tvdb_id, e)
        return None, f"TVDB series fetch failed: {e}"
    except ValueError:
        return None, "TVDB series fetch returned an unexpected response - see logs."

    poster_url = series.get('image') or series.get('poster', '')

    # Episode counts, for cross-checking against what's on disk. Paginated
    # in TVDB's real API; page 0 covers the vast majority of shows, and a
    # failure here shouldn't block getting the poster, which is the more
    # commonly useful half of this feature.
    season_counts = {}
    try:
        ep_resp = _tvdb_get(
            f'{TVDB_BASE_URL}/series/{tvdb_id}/episodes/default',
            headers={'Authorization': f'Bearer {token}'},
            timeout=15,
        )
        ep_resp.raise_for_status()
        episodes = ep_resp.json().get('data', {}).get('episodes', [])
        for ep in episodes:
            season_num = ep.get('seasonNumber')
            if season_num is not None and season_num > 0:  # skip specials (season 0)
                season_counts[season_num] = season_counts.get(season_num, 0) + 1
    except (requests.RequestException, ValueError) as e:
        log.warning("TVDB episode list fetch failed for id %s (poster still usable): %s", tvdb_id, e)

    return {
        'poster_url': poster_url,
        'name': series.get('name', ''),
        'season_episode_counts': season_counts,
        'genres': _extract_tvdb_genres(series),
    }, None


def get_series_details_for_tvdb_id(conn, tvdb_id):
    """tvdb_get_series_details, cached for TVDB_SERIES_CACHE_MAX_AGE_HOURS -
    this is what build_episode_grid calls on every show-detail page view,
    so without a cache a linked show means two live TVDB requests (up to
    ~30s combined on a slow/down TVDB) on every single visit to that page.
    Returns (details: dict|None, error: str|None), same shape as
    tvdb_get_series_details; a cache hit always reports no error."""
    row = conn.execute(
        f"SELECT poster_url, name, season_episode_counts, cached_at FROM {TVDB_SERIES_CACHE_TABLE} WHERE tvdb_id = ?",
        (tvdb_id,)
    ).fetchone()
    if row:
        try:
            cached_at = datetime.fromisoformat(row['cached_at'])
            fresh = (now_local() - cached_at) < timedelta(hours=TVDB_SERIES_CACHE_MAX_AGE_HOURS)
        except (TypeError, ValueError):
            fresh = False
        if fresh:
            try:
                counts = {int(k): v for k, v in json.loads(row['season_episode_counts']).items()}
            except (TypeError, ValueError, json.JSONDecodeError):
                counts = {}
            return {
                'poster_url': row['poster_url'] or '',
                'name': row['name'] or '',
                'season_episode_counts': counts,
                'genres': [],  # not needed by any current cached-path caller
            }, None

    details, err = tvdb_get_series_details(tvdb_id)
    if err or not details:
        # Don't cache a failure - an unreachable TVDB shouldn't poison the
        # cache for the next TVDB_SERIES_CACHE_MAX_AGE_HOURS; next request
        # just retries live, same as today's uncached behavior.
        return details, err

    conn.execute(
        f"""INSERT INTO {TVDB_SERIES_CACHE_TABLE} (tvdb_id, poster_url, name, season_episode_counts, cached_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(tvdb_id) DO UPDATE SET poster_url = excluded.poster_url, name = excluded.name,
                season_episode_counts = excluded.season_episode_counts, cached_at = excluded.cached_at""",
        (tvdb_id, details.get('poster_url', ''), details.get('name', ''),
         json.dumps(details.get('season_episode_counts', {})), now_local().isoformat())
    )
    conn.commit()
    return details, None


def _extract_tvdb_genres(series_data):
    """Pulls a plain list of genre names out of a TVDB extended-series
    response. Defensive about shape for the same reason as tvdb_search_series
    above (see its docstring, and the note on tvdb_get_token) - this has
    never run against the live API in this sandbox, and TVDB's published
    docs show 'genres' as a list of {'id', 'name'} objects, but a couple of
    real-world API wrappers have reported it flattened to plain strings
    instead, so both shapes are accepted here rather than assuming one."""
    raw = series_data.get('genres') or []
    genres = []
    for g in raw:
        if isinstance(g, dict):
            name = g.get('name')
        else:
            name = g
        if name:
            genres.append(str(name).strip().lower())
    return genres


def tvdb_get_series_genres(tvdb_id):
    """Genres + poster, for recommendation matching and the poster grid on
    the recommendations panel - a single call to the extended-series
    endpoint, skipping the episode-list fetch tvdb_get_series_details also
    does (irrelevant here and roughly doubles the request count when scored
    against a whole pool of candidates). Returns
    (genres: list[str], poster_url: str, error: str|None). An empty genre
    list with no error means TVDB responded but the series has no genres on
    record."""
    token, err = tvdb_get_token()
    if not token:
        return [], '', err

    try:
        resp = _tvdb_get(
            f'{TVDB_BASE_URL}/series/{tvdb_id}/extended',
            headers={'Authorization': f'Bearer {token}'},
            timeout=15,
        )
        resp.raise_for_status()
        series = resp.json().get('data', {})
    except requests.RequestException as e:
        log.error("TVDB genre fetch failed for id %s: %s", tvdb_id, e)
        return [], '', f"TVDB genre fetch failed: {e}"
    except ValueError:
        return [], '', "TVDB genre fetch returned an unexpected response - see logs."

    poster_url = series.get('image') or series.get('poster', '')
    return _extract_tvdb_genres(series), poster_url, None


def tvdb_get_series_profile(tvdb_id):
    """Airing status, first year, average runtime (minutes) and original
    network for a series, from one extended-series call. Returns
    ({'status','year','runtime','network'}, error|None); on failure the
    values are empty so the caller can cache the miss briefly."""
    empty = {'status': '', 'year': None, 'runtime': None, 'network': ''}
    token, err = tvdb_get_token()
    if not token:
        return empty, err
    try:
        resp = _tvdb_get(f'{TVDB_BASE_URL}/series/{tvdb_id}/extended',
                            headers={'Authorization': f'Bearer {token}'}, timeout=15)
        resp.raise_for_status()
        d = resp.json().get('data') or {}
    except (requests.RequestException, ValueError) as e:
        log.error("TVDB profile fetch failed for id %s: %s", tvdb_id, e)
        return empty, f"TVDB profile fetch failed: {e}"
    status = d.get('status')
    status = status.get('name') if isinstance(status, dict) else status
    network = d.get('originalNetwork')
    network = network.get('name') if isinstance(network, dict) else (network or '')
    year = None
    for raw in (d.get('year'), (d.get('firstAired') or '')[:4]):
        try:
            year = int(raw)
            break
        except (TypeError, ValueError):
            continue
    try:
        runtime = int(d.get('averageRuntime')) if d.get('averageRuntime') else None
    except (TypeError, ValueError):
        runtime = None
    return {'status': str(status or '').strip().lower(), 'year': year, 'runtime': runtime, 'network': str(network or '')}, None


def tvdb_get_series_status(tvdb_id):
    """TVDB's airing status for a series, lower-cased ('ended', 'continuing',
    'upcoming'), or '' when unknown. Returns (status, error|None)."""
    token, err = tvdb_get_token()
    if not token:
        return '', err
    try:
        resp = _tvdb_get(f'{TVDB_BASE_URL}/series/{tvdb_id}/extended',
                            headers={'Authorization': f'Bearer {token}'}, timeout=15)
        resp.raise_for_status()
        status = (resp.json().get('data') or {}).get('status') or {}
        name = status.get('name') if isinstance(status, dict) else status
        return str(name or '').strip().lower(), None
    except (requests.RequestException, ValueError) as e:
        log.error("TVDB status fetch failed for id %s: %s", tvdb_id, e)
        return '', f"TVDB status fetch failed: {e}"


# Recommendations are matched purely against your own pool - shows already
# sitting on disk, never promoted - never against TVDB's wider catalog, so
# nothing gets suggested that you don't already have. See
# _migrate_v10_genre_recommendation_cache for why there are two caches.
GENRE_CACHE_MAX_AGE_DAYS = 30
POOL_RECOMMENDATION_SCAN_CAP = 40  # TVDB calls per request, for a not-yet-cached pool
GENERIC_GENRE_THRESHOLD = 0.5  # a genre held by more than this fraction of the scanned pool counts for less

# Suggestion scoring. A candidate's score is how related it is to the show
# that is ending, plus how much it adds to the rest of your week, minus how
# closely it duplicates something already on it, minus fatigue for having
# been shown week after week, plus a nudge for a length you can finish.
SUGGEST_RELATED_WEIGHT = 4.0
SUGGEST_GAP_BONUS = 1.5
SUGGEST_SEASON_SCALE = 2.5      # seasonal bonuses were tuned against the old, smaller scale
SUGGEST_CROWD_PENALTY = 3.0
SUGGEST_FATIGUE_STEP = 0.75
SUGGEST_FATIGUE_MAX_WEEKS = 4
SUGGEST_JITTER = 0.6            # small weekly shuffle so near-equal picks rotate
SUGGEST_CONTRAST_MIN_GAP = 0.5  # an unrelated show must be mostly new to your week to be offered
SUGGEST_FIT_CHECK_LIMIT = 25    # candidates whose folders are counted for length
SUGGEST_DISMISS_DAYS = 90
SUGGEST_TASTE_WEIGHT = 1.5            # how much your own watching history counts
SUGGEST_ENDED_BONUS = 1.0             # a finished series won't stall or need a cooldown
SUGGEST_CONTINUING_PENALTY = 0.5
SUGGEST_ERA_BONUS = 0.4               # first aired within 5 years of the show it follows
SUGGEST_RUNTIME_BONUS = 0.3           # episode length within 10 minutes of it
SUGGEST_WATCHED_EXCLUDE_DAYS = 365    # finished this recently: not suggested at all
SUGGEST_WATCHED_MEMORY_DAYS = 1095    # ...and discouraged for a couple of years after
SUGGEST_WATCHED_PENALTY = 2.0
SUGGEST_PROFILE_FETCH_CAP = 24        # TVDB profile lookups per request (made in parallel)
SUGGEST_ENRICH_TOP = 8                # candidates checked in detail for each pick
SUGGEST_LIST_SIZE = 5


def _weekly_pace(shows):
    """Typical episodes per week across the active schedule (default 2)."""
    rates = []
    for sh in shows:
        if sh['paused'] or sh['completed_at']:
            continue
        rates.append(max(1, int(sh.get('episodes_per_drop') or 1)) * max(1, len(parse_release_days(sh['release_days']))))
    return (sum(rates) / len(rates)) if rates else 2.0


def _length_fit(weeks_to_finish):
    """Nudge towards series you can get through at your usual pace."""
    if weeks_to_finish <= 12:
        return 1.0
    if weeks_to_finish <= 26:
        return 0.5
    if weeks_to_finish <= 52:
        return 0.0
    return -1.0


def _genre_cache_is_fresh(cached_at_str):
    try:
        cached_at = datetime.fromisoformat(cached_at_str)
    except (TypeError, ValueError):
        return False
    return (now_local() - cached_at) < timedelta(days=GENRE_CACHE_MAX_AGE_DAYS)


def get_genre_data_for_tvdb_id(conn, tvdb_id):
    """Genres + poster for a known TVDB id, cached - shared by an
    already-linked show (its own tvdb_id) and a pool folder once
    resolve_pool_folder_tvdb_id has found one for it. Returns
    {'genres': list[str], 'poster_url': str}."""
    row = conn.execute(
        f"SELECT genres, poster_url, cached_at FROM {TVDB_GENRE_CACHE_TABLE} WHERE tvdb_id = ?", (tvdb_id,)
    ).fetchone()
    if row and _genre_cache_is_fresh(row['cached_at']):
        return {'genres': [g for g in row['genres'].split(',') if g], 'poster_url': row['poster_url'] or ''}

    genres, poster_url, _err = tvdb_get_series_genres(tvdb_id)
    conn.execute(
        f"""INSERT INTO {TVDB_GENRE_CACHE_TABLE} (tvdb_id, genres, poster_url, cached_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(tvdb_id) DO UPDATE SET genres = excluded.genres, poster_url = excluded.poster_url, cached_at = excluded.cached_at""",
        (tvdb_id, ",".join(genres), poster_url, now_local().isoformat())
    )
    conn.commit()
    return {'genres': genres, 'poster_url': poster_url}


_RELEASE_JUNK_RE = re.compile(
    r'\b(1080p|720p|2160p|4k|hdtv|webrip|web-?dl|bluray|brrip|dvdrip|x264|x265|hevc|aac|'
    r'complete|season\s?\d+|s\d{1,2}(e\d{1,3})?)\b', re.IGNORECASE
)


def _normalize_show_name_for_tvdb_search(folder_name):
    """Pool folder names often carry download/release naming, not clean
    show titles ('Show.Name.2019.S01.1080p.WEBRip.x264-GROUP') - searched
    as-is, TVDB frequently finds nothing, which silently shrinks the whole
    recommendation pool down to whichever handful of folders happened to be
    named cleanly. Strips the common junk tokens and normalizes separators
    to spaces; the ORIGINAL folder_name is still what's cached, displayed,
    and queued - only the string sent to TVDB's search changes."""
    name = folder_name.replace('.', ' ').replace('_', ' ')
    name, junk_found = _RELEASE_JUNK_RE.subn(' ', name)
    if junk_found:
        # trailing release-group tag, e.g. "-GROUP". Only when release junk was
        # present, or 'Spider-Man' would lose its 'Man'.
        name = re.sub(r'-[A-Za-z0-9]+$', ' ', name)
    name = re.sub(r'\s+', ' ', name).strip()
    return name or folder_name


_YEAR_RE = re.compile(r'[\s(\[]((?:19|20)\d{2})[\s)\]]*$|\(((?:19|20)\d{2})\)')
_COUNTRY_TAG_RE = re.compile(r'\s*\((?:us|uk|au|ca|nz)\)\s*$', re.IGNORECASE)


def _title_key(name):
    """A title reduced to what actually identifies it: no accents, case,
    punctuation, '&' vs 'and', leading 'the', or country tag. 'Avatar - Seven
    Havens' and 'Avatar: Seven Havens' come out identical."""
    t = unicodedata.normalize('NFKD', name or '')
    t = ''.join(ch for ch in t if not unicodedata.combining(ch)).lower()
    t = _COUNTRY_TAG_RE.sub('', t).replace('&', ' and ')
    t = re.sub(r"['\u2019]", '', t)
    t = re.sub(r"[^a-z0-9]+", ' ', t).strip()
    t = re.sub(r'^the ', '', t)
    # initialisms: 'S W A T' (from 'S.W.A.T.') -> 'swat'
    t = re.sub(r'\b([a-z0-9])(?: ([a-z0-9]))+\b', lambda m: m.group(0).replace(' ', ''), t)
    return t


def _split_year(name):
    """('Show Name (2019)') -> ('Show Name', 2019); no year -> (name, None)."""
    m = _YEAR_RE.search(name or '')
    if not m:
        return name, None
    year = int(m.group(1) or m.group(2))
    return (name[:m.start()] + name[m.end():]).strip(' -._') or name, year


def tvdb_pick_best(name, results, year=None):
    """Chooses the right TVDB result for a folder/show name instead of
    trusting whichever came first: title similarity decides, an exact title
    and a matching year push a candidate up, a conflicting year pushes it
    down, and TVDB's own order only breaks ties. Returns the result, or None
    when nothing is close enough to be confident (a wrong poster is worse
    than no poster)."""
    want = _title_key(name)
    if not want or not results:
        return None
    best, best_score = None, 0.0
    for rank, r in enumerate(results):
        got = _title_key(r.get('name'))
        if not got:
            continue
        score = SequenceMatcher(None, want, got).ratio()
        if want == got:
            score += 0.3
        elif want in got or got in want:
            score -= 0.05   # 'Avatar' is not 'Avatar: The Last Airbender'
        r_year = str(r.get('year') or '')[:4]
        if year and r_year.isdigit():
            if int(r_year) == year:
                score += 0.25
            elif abs(int(r_year) - year) > 1:
                score -= 0.25
        score -= rank * 0.01
        if score > best_score:
            best, best_score = r, score
    return best if best is not None and best_score >= 0.7 else None


def _plexmatch_tvdb_id(folder_name):
    """A TvdbId written in the folder's own .plexmatch file (Sonarr and Plex
    both write one) is the truth, so it beats any search."""
    for base in (POOL_DIR, ANIMATION_POOL_DIR, VAULT_DIR, PLEX_BASE_DIR):
        if not base:
            continue
        try:
            with open(os.path.join(base, folder_name, '.plexmatch'), encoding='utf-8', errors='ignore') as fh:
                for line in fh:
                    m = re.match(r'\s*tvdbid\s*:\s*(\d+)', line, re.IGNORECASE)
                    if m:
                        return int(m.group(1))
        except OSError:
            continue
    return None


def tvdb_match_folder(folder_name):
    """Best TVDB id for a folder name: .plexmatch first, then a search whose
    results are scored against the cleaned title and year. Returns int|None."""
    pinned = _plexmatch_tvdb_id(folder_name)
    if pinned:
        return pinned
    cleaned = _normalize_show_name_for_tvdb_search(folder_name)
    title, year = _split_year(cleaned)
    for query in dict.fromkeys([title, cleaned]):
        results, _err = tvdb_search_series(query)
        hit = tvdb_pick_best(title, results, year)
        if hit:
            return hit['tvdb_id']
    return None


def resolve_pool_folder_tvdb_id(conn, folder_name):
    """TVDB id for a pool folder name, cached - the fuzzy, search-based half
    of recommendation matching. Returns int|None (None if TVDB has no
    confident match, which is cached too so it isn't re-searched forever)."""
    row = conn.execute(
        f"SELECT tvdb_id, cached_at FROM {POOL_TVDB_CACHE_TABLE} WHERE folder_name = ?", (folder_name,)
    ).fetchone()
    if row and _genre_cache_is_fresh(row['cached_at']):
        return row['tvdb_id']

    tvdb_id = tvdb_match_folder(folder_name)
    conn.execute(
        f"""INSERT INTO {POOL_TVDB_CACHE_TABLE} (folder_name, tvdb_id, cached_at) VALUES (?, ?, ?)
            ON CONFLICT(folder_name) DO UPDATE SET tvdb_id = excluded.tvdb_id, cached_at = excluded.cached_at""",
        (folder_name, tvdb_id, now_local().isoformat())
    )
    conn.commit()
    return tvdb_id


def get_pool_folder_poster(conn, folder_name):
    """Poster URL for a pool folder name, if TVDB has a confident match -
    for the pool page and the add-series search, which both want a small
    thumbnail next to a folder someone hasn't added yet. Shares its two
    cache tables (pool_tvdb_cache, tvdb_genre_cache) with the genre
    recommendation matching above, so a folder resolved by either feature
    costs nothing extra in the other. Returns '' when there's no TVDB key
    configured, no match, or TVDB lists no artwork."""
    tvdb_id = resolve_pool_folder_tvdb_id(conn, folder_name)
    if not tvdb_id:
        return ''
    return get_genre_data_for_tvdb_id(conn, tvdb_id).get('poster_url', '') or ''


WEEKDAY_NAMES = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']


# How strongly two similar shows dislike being near each other in the week,
# by circular distance in days (same day, next day, two days apart).
BALANCE_NEARNESS_PENALTY = {0: 6.0, 1: 3.0, 2: 1.0}
BALANCE_MOVE_COST = 0.5   # each show moved must buy at least this much improvement
BALANCE_PROFILE_FETCH_CAP = 10   # uncached TVDB runtime lookups per balance run


def _circ_dist(a, b):
    d = abs(a - b) % 7
    return min(d, 7 - d)


def plan_week_balance(shows=None):
    """Proposes release-day moves that (1) spread shows evenly over the week
    so no day piles up, and (2) keep genre-similar shows off the same and
    neighbouring days. Only shows with a single release day move; daily or
    multi-day shows stay put but still count towards each day's load, and
    paused or finished shows are ignored. Each move must earn at least
    BALANCE_MOVE_COST, so a week that is already fine is left alone.

    Returns {'moves': [{'id','name','from','to','why'}], 'before': [7 counts],
    'after': [7 counts], 'movable': n}. Nothing is changed."""
    shows = load_shows() if shows is None else shows
    active = [sh for sh in shows if not sh['paused'] and not sh['completed_at']]
    days_of = {sh['id']: sorted(set(parse_release_days(sh['release_days']))) for sh in active}
    movable = [sh for sh in active if len(days_of[sh['id']]) == 1]

    genres = {}
    with closing(get_db()) as conn:
        for sh in active:
            g = set()
            if sh.get('tvdb_id'):
                try:
                    g = set(get_genre_data_for_tvdb_id(conn, sh['tvdb_id']).get('genres', []))
                except Exception as e:
                    log.warning("Genres unavailable for '%s' while balancing: %s", sh['show_name'], e)
            genres[sh['id']] = g
    # Genres on most shows (drama, comedy) say nothing about similarity.
    counts = {}
    for g in genres.values():
        for x in g:
            counts[x] = counts.get(x, 0) + 1
    common = {x for x, n in counts.items() if active and n / len(active) > 0.5}
    distinct = {i: g - common for i, g in genres.items()}

    def sim(i, j):
        a, b = distinct[i], distinct[j]
        return len(a & b) / len(a | b) if a and b else 0.0

    ids = [sh['id'] for sh in active]
    name = {sh['id']: sh['show_name'] for sh in active}
    orig = {i: days_of[i][0] for i in days_of if len(days_of[i]) == 1}
    pos = {i: list(days_of[i]) for i in ids}          # days each show currently occupies
    start_pos = {i: list(days_of[i]) for i in ids}    # where everything started, for the explanations
    sims = {(i, j): sim(i, j) for i in ids for j in ids if i != j}

    # Viewing time per drop: average episode runtime x episodes per drop, so
    # two 40-minute shows weigh more than two 20-minute ones. Unknown runtimes
    # use the median of the known ones. The balancing itself works in units of
    # the average show (weight 1.0), which keeps it on the same scale as the
    # similarity penalties, and makes equal-length shows behave as a plain count.
    runtime_of = {}
    with closing(get_db()) as conn:
        fetches = 0
        for sh in active:
            if not sh.get('tvdb_id'):
                continue
            try:
                prof = get_profile_for_tvdb_id(conn, sh['tvdb_id'], allow_fetch=False)
                if prof is None and fetches < BALANCE_PROFILE_FETCH_CAP:
                    fetches += 1
                    prof = get_profile_for_tvdb_id(conn, sh['tvdb_id'])
            except Exception as e:
                log.warning("Runtime unavailable for '%s' while balancing: %s", sh['show_name'], e)
                continue
            if prof and prof.get('runtime'):
                runtime_of[sh['id']] = prof['runtime']
    known = sorted(runtime_of.values())
    fallback_runtime = known[len(known) // 2] if known else None
    minutes = {}
    for sh in active:
        rt = runtime_of.get(sh['id']) or fallback_runtime or 1
        minutes[sh['id']] = rt * max(1, int(sh.get('episodes_per_drop') or 1))
    mean_minutes = sum(minutes.values()) / len(minutes) if minutes else 1
    weight = {i: minutes[i] / mean_minutes for i in ids}
    have_runtimes = fallback_runtime is not None

    W = BALANCE_NEARNESS_PENALTY

    def near_pen(d, j):
        """Penalty for sitting on day d next to show j wherever j drops."""
        return max(W.get(_circ_dist(d, dj), 0.0) for dj in pos[j])

    load = [0.0] * 7          # weighted viewing time per day, in average-show units
    for i in ids:
        for d in pos[i]:
            load[d] += weight[i]

    def day_counts_and_minutes():
        counts_, mins_ = [0] * 7, [0] * 7
        for i in ids:
            for d in pos[i]:
                counts_[d] += 1
                mins_[d] += minutes[i]
        return counts_, mins_
    before, before_min = day_counts_and_minutes()
    before_load = list(load)
    mov_ids = sorted((sh['id'] for sh in movable), key=lambda i: name[i].lower())
    # A show that drops most days of the week is on every day, so no move can
    # get away from it: it must not count as a clashing neighbour (nor be
    # named as the reason for a move).
    EVERYWHERE = 5
    similar = {i: [j for j in ids if j != i and sims[(i, j)] > 0 and len(days_of[j]) < EVERYWHERE] for i in ids}
    # pen[i][d]: total similarity penalty for show i if it sat on day d.
    pen = {i: [sum(sims[(i, j)] * near_pen(d, j) for j in similar[i]) for d in range(7)] for i in ids}

    def relocate(m, b):
        """Move single-day show m to day b, keeping load and pen up to date."""
        a = pos[m][0]
        load[a] -= weight[m]
        load[b] += weight[m]
        old = [near_pen(d, m) for d in range(7)]
        pos[m] = [b]
        new = [near_pen(d, m) for d in range(7)]
        for i in similar[m]:
            for d in range(7):
                pen[i][d] += sims[(i, m)] * (new[d] - old[d])

    for _ in range(400):
        best, best_delta = None, -1e-9
        for i in mov_ids:
            a = pos[i][0]
            for b in range(7):
                if b == a:
                    continue
                w = weight[i]
                delta = ((load[b] + w) ** 2 - load[b] ** 2) + ((load[a] - w) ** 2 - load[a] ** 2)
                delta += pen[i][b] - pen[i][a]
                delta += BALANCE_MOVE_COST * ((b != orig[i]) - (a != orig[i]))
                if delta < best_delta - 1e-9:
                    best, best_delta = ('move', i, b), delta
        for x in range(len(mov_ids)):
            for y in range(x + 1, len(mov_ids)):
                i, j = mov_ids[x], mov_ids[y]
                a, b = pos[i][0], pos[j][0]
                if a == b:
                    continue
                sij = sims[(i, j)]
                # i leaves a for b while j goes the other way, so each day's
                # load shifts by the difference in the two shows' weights.
                shift = weight[j] - weight[i]
                delta = (((load[a] + shift) ** 2 - load[a] ** 2) + ((load[b] - shift) ** 2 - load[b] ** 2)
                         + pen[i][b] - pen[i][a] + pen[j][a] - pen[j][b]
                         + 2 * sij * (W.get(_circ_dist(a, b), 0.0) - W[0]))
                delta += BALANCE_MOVE_COST * ((b != orig[i]) - (a != orig[i]) + (a != orig[j]) - (b != orig[j]))
                if delta < best_delta - 1e-9:
                    best, best_delta = ('swap', i, j), delta
        if not best:
            break
        if best[0] == 'move':
            relocate(best[1], best[2])
        else:
            _, i, j = best
            a, b = pos[i][0], pos[j][0]
            relocate(i, b)
            relocate(j, a)

    moves = []
    for i in mov_ids:
        a, b = orig[i], pos[i][0]
        if a == b:
            continue
        reasons = []
        if before_load[a] >= before_load[b] + 2 * weight[i] or before[a] >= before[b] + 2:
            if have_runtimes:
                reasons.append(f"{WEEKDAY_NAMES[a]} had {before[a]} shows (~{before_min[a]} min), "
                               f"{WEEKDAY_NAMES[b]} had {before[b]} (~{before_min[b]} min)")
            else:
                reasons.append(f"{WEEKDAY_NAMES[a]} had {before[a]} shows, {WEEKDAY_NAMES[b]} had {before[b]}")
        # strongest similar show it used to sit close to
        was_near = lambda j: max(W.get(_circ_dist(a, dj), 0.0) for dj in start_pos[j])
        worst = max((j for j in similar[i] if was_near(j) > 0),
                    key=lambda j: sims[(i, j)] * was_near(j), default=None)
        if worst is not None:
            shared = sorted(distinct[i] & distinct[worst])
            reasons.append(f"was {'on the same day as' if was_near(worst) >= W[0] else 'near'} {name[worst]} ({', '.join(shared)})")
        moves.append({'id': i, 'name': name[i], 'from': a, 'to': b,
                      'why': '; '.join(reasons) or 'evens out the week'})
    after, after_min = day_counts_and_minutes()
    return {'moves': moves, 'before': before, 'after': after, 'movable': len(movable),
            'before_minutes': before_min if have_runtimes else None,
            'after_minutes': after_min if have_runtimes else None}


@app.route('/api/balance-week', methods=['POST'])
def api_balance_week():
    """Preview (default) or apply (confirm=1) the proposed release-day moves."""
    plan = plan_week_balance()
    plan['days'] = WEEKDAY_NAMES
    if request.form.get('confirm') != '1' and not (request.get_json(silent=True) or {}).get('confirm'):
        return jsonify({"status": "success", **plan})
    applied = 0
    with closing(get_db()) as conn:
        for m in plan['moves']:
            row = conn.execute(f"SELECT show_name, release_days FROM {TABLE_NAME} WHERE id = ?", (m['id'],)).fetchone()
            if not row or sorted(set(parse_release_days(row['release_days']))) != [m['from']]:
                continue   # changed since the preview - leave it alone
            conn.execute(f"UPDATE {TABLE_NAME} SET release_day = ?, release_days = ? WHERE id = ?",
                         (m['to'], str(m['to']), m['id']))
            log_history(conn, m['id'], row['show_name'], 'edited',
                        f"balanced the week: {WEEKDAY_NAMES[m['from']]} -> {WEEKDAY_NAMES[m['to']]}")
            applied += 1
        conn.commit()
    sync_discord_schedule_message_async()
    return jsonify({"status": "success", "message": f"Moved {applied} show{'s' if applied != 1 else ''}.", "applied": applied})


def suggest_release_day(candidate_genres=None, exclude_ids=(), prefer_days=(), extra_days=()):
    """Picks a weekday for a show being added, instead of the form always
    landing on the same hardcoded default regardless of what's already
    scheduled. Primarily load-balances: counts how many of your other
    shows already drip on each weekday (active, cooldown, and paused all
    still hold their configured day) and picks the lightest one. When
    several days are tied for lightest and TVDB genres are available for
    both the candidate and your existing shows, ties are broken toward
    the day that shares the fewest genres with the new show, so a pile of
    similar shows doesn't all land on the same day just because it was
    the first bucket. Returns (day: int 0-6, reason: str)."""
    shows = [sh for sh in load_shows() if sh['id'] not in set(exclude_ids)]
    day_counts = {d: 0 for d in range(7)}
    day_genres = {d: set() for d in range(7)}
    candidate_genre_set = set(candidate_genres or [])
    for d in extra_days:      # days already spoken for (queued shows, days picked a moment ago)
        day_counts[d] += 1

    if candidate_genre_set:
        with closing(get_db()) as conn:
            for s in shows:
                genres = set()
                if s.get('tvdb_id'):
                    genres = set(get_genre_data_for_tvdb_id(conn, s['tvdb_id']).get('genres', []))
                for d in parse_release_days(s['release_days']):
                    day_counts[d] += 1
                    day_genres[d] |= genres
    else:
        for s in shows:
            for d in parse_release_days(s['release_days']):
                day_counts[d] += 1

    lightest = min(day_counts.values())
    tied_days = [d for d in range(7) if day_counts[d] == lightest]

    if len(tied_days) == 1 or not candidate_genre_set:
        best_day = min(tied_days, key=lambda d: (d not in prefer_days, d))
    else:
        best_day = min(tied_days, key=lambda d: (len(day_genres[d] & candidate_genre_set), d not in prefer_days, d))

    if lightest == 0:
        reason = f"nothing else drips on {WEEKDAY_NAMES[best_day]} yet."
    else:
        reason = (
            f"{WEEKDAY_NAMES[best_day]} is your lightest day "
            f"({lightest} show{'s' if lightest != 1 else ''} already there)."
        )
        if candidate_genre_set and len(tied_days) > 1 and not (day_genres[best_day] & candidate_genre_set):
            reason += " it's also clear of shows in the same genre."

    return best_day, reason


# Gentle seasonal nudges for the "up next" suggestions. Each theme is active
# between two (month, day) dates (the window may wrap past New Year) and
# favours pool shows that either carry one of its TVDB genres or have a
# matching word in the folder name. It only adds to a show's score; a strong
# genre match with the show that's ending can still outrank it.
SEASONAL_BONUS = 2   # events (Halloween, Christmas, Valentine's)
SEASON_BONUS = 1     # the broad seasons: only a nudge among shows that already match
SEASONAL_MAX_SLOTS = 2
# Events come first and win over the broad season they fall inside. Windows are
# (month, day) pairs and may wrap past New Year. Seasons are northern-hemisphere.
SEASONAL_THEMES = [
    {'label': 'Halloween', 'start': (9, 20), 'end': (11, 1), 'bonus': SEASONAL_BONUS, 'include_unmatched': True,
     'genres': {'horror', 'thriller', 'mystery', 'supernatural', 'suspense'},
     'words': ('halloween', 'haunt', 'ghost', 'witch', 'vampire', 'zombie', 'horror', 'scream', 'creep', 'nightmare', 'monster')},
    {'label': 'Christmas', 'start': (11, 25), 'end': (1, 2), 'bonus': SEASONAL_BONUS, 'include_unmatched': True,
     'genres': {'family', 'holiday'},
     'words': ('christmas', 'xmas', 'holiday', 'santa')},
    {'label': "Valentine's", 'start': (2, 1), 'end': (2, 14), 'bonus': SEASONAL_BONUS, 'include_unmatched': True,
     'genres': {'romance'},
     'words': ('love', 'romance', 'valentine')},
    {'label': 'Spring', 'start': (3, 1), 'end': (5, 31), 'bonus': SEASON_BONUS, 'include_unmatched': False,
     'genres': {'comedy', 'romance', 'family', 'animation'}, 'words': ()},
    {'label': 'Summer', 'start': (6, 1), 'end': (8, 31), 'bonus': SEASON_BONUS, 'include_unmatched': False,
     'genres': {'adventure', 'action', 'comedy', 'travel', 'reality'}, 'words': ()},
    {'label': 'Autumn', 'start': (9, 1), 'end': (11, 30), 'bonus': SEASON_BONUS, 'include_unmatched': False,
     'genres': {'drama', 'mystery', 'crime', 'thriller'}, 'words': ()},
    {'label': 'Winter', 'start': (12, 1), 'end': (2, 29), 'bonus': SEASON_BONUS, 'include_unmatched': False,
     'genres': {'drama', 'fantasy', 'family', 'science fiction', 'history'}, 'words': ()},
]


def current_seasonal_theme(today=None):
    """The seasonal theme active on `today` (default: today), or None."""
    today = today or today_local()
    md = (today.month, today.day)
    for theme in SEASONAL_THEMES:
        start, end = theme['start'], theme['end']
        if (start <= md <= end) if start <= end else (md >= start or md <= end):
            return theme
    return None


def _seasonal_hit(theme, folder_name, genres):
    if not theme:
        return False
    if theme['genres'] & set(genres):
        return True
    if not theme['words']:
        return False
    pattern = r'\b(?:' + '|'.join(re.escape(w) for w in theme['words']) + ')'
    return re.search(pattern, folder_name, re.IGNORECASE) is not None


def _rotation_key(name, today):
    """A stable-for-the-week pseudo-random number per show, so ties between
    equally good suggestions reshuffle each week instead of always favouring
    the start of the alphabet."""
    iso = today.isocalendar()
    return int(hashlib.md5(f"{name}|{iso[0]}-{iso[1]}".encode()).hexdigest()[:8], 16)


def _pool_folder_is_cached(conn, folder_name):
    row = conn.execute(f"SELECT cached_at FROM {POOL_TVDB_CACHE_TABLE} WHERE folder_name = ?", (folder_name,)).fetchone()
    return bool(row) and _genre_cache_is_fresh(row['cached_at'])


def _genre_is_cached(conn, tvdb_id):
    row = conn.execute(f"SELECT cached_at FROM {TVDB_GENRE_CACHE_TABLE} WHERE tvdb_id = ?", (tvdb_id,)).fetchone()
    return bool(row) and _genre_cache_is_fresh(row['cached_at'])


def pool_dirs():
    """The configured pool folders: POOL_DIR first, then the animation pool if
    one is set and differs."""
    dirs = [POOL_DIR]
    if ANIMATION_POOL_DIR and os.path.normpath(ANIMATION_POOL_DIR) != os.path.normpath(POOL_DIR):
        dirs.append(ANIMATION_POOL_DIR)
    return dirs


def list_pool_folders():
    """[(folder_name, pool_dir)] across every pool, sorted by name. If the same
    name is in both pools the first (POOL_DIR) wins."""
    seen, out = set(), []
    for pool in pool_dirs():
        if not os.path.isdir(pool):
            continue
        try:
            with os.scandir(pool) as it:
                names = [d.name for d in it if d.is_dir()]
        except OSError as e:
            log.error("Could not read pool directory %s: %s", pool, e)
            continue
        for n in names:
            if n.lower() not in seen:
                seen.add(n.lower())
                out.append((n, pool))
    return sorted(out, key=lambda x: x[0].lower())


def find_pool_for(show_name):
    """The pool folder that contains a directory called show_name, or None."""
    for pool in pool_dirs():
        if os.path.isdir(os.path.join(pool, show_name)):
            return pool
    return None


POOL_MARK_FIELDS = ('shortlist', 'rewatchable', 'animation')
SUGGEST_SHORTLIST_BONUS = 2.5


def get_pool_marks(conn):
    """{lowercase folder name: {'shortlist': bool, 'rewatchable': bool, 'animation': bool}}"""
    return {r['name_key']: {f: bool(r[f]) for f in POOL_MARK_FIELDS}
            for r in conn.execute(f"SELECT * FROM {POOL_MARKS_TABLE}").fetchall()}


def set_pool_marks(conn, names, field, value):
    """Sets one mark on many pool folders; a row with every mark off is removed."""
    if field not in POOL_MARK_FIELDS:
        raise ValueError(f"unknown mark '{field}'")
    for name in names:
        key = str(name).strip().lower()
        if not key:
            continue
        conn.execute(f"INSERT OR IGNORE INTO {POOL_MARKS_TABLE} (name_key) VALUES (?)", (key,))
        conn.execute(f"UPDATE {POOL_MARKS_TABLE} SET {field} = ? WHERE name_key = ?", (1 if value else 0, key))
    conn.execute(f"DELETE FROM {POOL_MARKS_TABLE} WHERE shortlist = 0 AND rewatchable = 0 AND animation = 0")
    conn.commit()


def pool_folder_cached_facts(conn, folder_name):
    """Genres and airing status for a pool folder from the caches only - never
    calls TVDB, so the pool page stays quick. Empty when it is not cached yet."""
    row = conn.execute(f"SELECT tvdb_id FROM {POOL_TVDB_CACHE_TABLE} WHERE folder_name = ?", (folder_name,)).fetchone()
    if not row or not row['tvdb_id']:
        return {'genres': [], 'status': ''}
    g = conn.execute(f"SELECT genres FROM {TVDB_GENRE_CACHE_TABLE} WHERE tvdb_id = ?", (row['tvdb_id'],)).fetchone()
    p = conn.execute(f"SELECT status FROM {TVDB_PROFILE_CACHE_TABLE} WHERE tvdb_id = ?", (row['tvdb_id'],)).fetchone()
    return {'genres': [x for x in (g['genres'].split(',') if g else []) if x],
            'status': (p['status'] if p and p['status'] else '')}


def show_is_animated(show):
    """Animated by TVDB genre ('animation'/'anime') or by your own tag."""
    tags = {t.lower() for t in parse_tags(show.get('tags') or '')}
    if tags & {'animation', 'animated', 'anime'}:
        return True
    try:
        with closing(get_db()) as conn:
            mark = conn.execute(f"SELECT animation FROM {POOL_MARKS_TABLE} WHERE name_key = ?",
                                (str(show.get('show_name', '')).lower(),)).fetchone()
        if mark and mark['animation']:
            return True
    except sqlite3.Error:
        pass
    if show.get('tvdb_id'):
        try:
            with closing(get_db()) as conn:
                genres = set(get_genre_data_for_tvdb_id(conn, show['tvdb_id']).get('genres', []))
            return bool(genres & {'animation', 'anime'})
        except Exception as e:
            log.warning("Could not check genres for '%s': %s", show.get('show_name'), e)
    return False


def return_pool_dir(show):
    """Where a finished or removed show's folder goes back to: the pool it was
    promoted from, else the animation pool for animated shows, else POOL_DIR."""
    stored = show.get('pool_dir')
    if stored and stored in pool_dirs():
        return stored
    if ANIMATION_POOL_DIR and show_is_animated(show):
        return pool_dirs()[-1]
    return POOL_DIR


def _taste_affinity(shows_genres, generic):
    """Per-genre sentiment in [-1, 1] from how you actually use the app.
    shows_genres: [(genre_set, weight)] - weight is positive for shows you
    watch or finished and negative for ones you turned down. Generic genres
    are ignored, and a genre seen only once or twice is trusted less."""
    num, den = {}, {}
    for genres, w in shows_genres:
        for g in set(genres) - generic:
            num[g] = num.get(g, 0.0) + w
            den[g] = den.get(g, 0.0) + abs(w)
    return {g: (num[g] / den[g]) * min(1.0, den[g] / 3.0) for g in num if den[g]}


# ---------------------------------------------------------------------------
# Warming the TVDB caches. Suggestions need genres for every pool folder and a
# profile for the front-runners; each is one slow web call. They are made
# several at a time, and a background thread fills the caches ahead of time
# (at start-up and after the nightly run) so a page rarely waits on TVDB.
# ---------------------------------------------------------------------------
TVDB_PARALLEL_WORKERS = 8
BACKGROUND_WARMING = True
_warm_lock = threading.Lock()


def _run_parallel(fn, items):
    """Calls fn(item) for every item, several at a time, each on its own
    thread (so fn should open its own database connection). Returns False
    without doing anything when parallelism is switched off."""
    items = list(items)
    if TVDB_PARALLEL_WORKERS < 2 or len(items) < 2:
        return False
    tvdb_get_token()      # log in once up front rather than once per worker

    def safe(item):
        try:
            fn(item)
        except Exception as e:
            log.warning("TVDB lookup failed for %r: %s", item, e)

    with ThreadPoolExecutor(max_workers=min(TVDB_PARALLEL_WORKERS, len(items))) as pool:
        list(pool.map(safe, items))
    return True


def _prefetch_pool_lookups(conn, folders, limit):
    """Resolves up to `limit` uncached pool folders to TVDB ids, then fetches
    genres for up to `limit` uncached ids, in parallel. The normal serial pass
    that follows then finds those cached."""
    def resolve(folder):
        with closing(get_db()) as c:
            resolve_pool_folder_tvdb_id(c, folder)

    def genres(tvdb_id):
        with closing(get_db()) as c:
            get_genre_data_for_tvdb_id(c, tvdb_id)

    todo = [f for f in folders if not _pool_folder_is_cached(conn, f)][:limit]
    _run_parallel(resolve, todo)
    ids, seen = [], set()
    for f in folders:
        row = conn.execute(f"SELECT tvdb_id FROM {POOL_TVDB_CACHE_TABLE} WHERE folder_name = ?", (f,)).fetchone()
        tid = row['tvdb_id'] if row else None
        if tid and tid not in seen and not _genre_is_cached(conn, tid):
            seen.add(tid)
            ids.append(tid)
    _run_parallel(genres, ids[:limit])


def _prefetch_profiles(conn, ctx, cands):
    """Fetches the TVDB profiles that scoring is about to ask for, in
    parallel, within the per-request budget."""
    room = SUGGEST_PROFILE_FETCH_CAP - ctx['profile_fetches']
    need, seen = [], set()
    for c in cands:
        if c['name'] in ctx['enrich'] or c['tvdb_id'] in seen:
            continue
        seen.add(c['tvdb_id'])
        if get_profile_for_tvdb_id(conn, c['tvdb_id'], allow_fetch=False) is None:
            need.append(c['tvdb_id'])
    need = need[:max(room, 0)]

    def profile(tvdb_id):
        with closing(get_db()) as c:
            get_profile_for_tvdb_id(c, tvdb_id, allow_fetch=True)

    if _run_parallel(profile, need):
        ctx['profile_fetches'] += len(need)


def warm_suggestion_caches(max_seconds=900):
    """Fills the genre and profile caches for the whole pool ahead of time.
    One run at a time; stops after max_seconds. Safe to call repeatedly."""
    if not _warm_lock.acquire(blocking=False):
        return
    try:
        if not get_setting('tvdb_api_key', '').strip():
            return
        deadline = time.monotonic() + max_seconds
        with closing(get_db()) as conn:
            folders = [n for n, _p in list_pool_folders()]
            while time.monotonic() < deadline:
                before = sum(1 for f in folders if not _pool_folder_is_cached(conn, f))
                _prefetch_pool_lookups(conn, folders, limit=80)
                after = sum(1 for f in folders if not _pool_folder_is_cached(conn, f))
                if after == 0 or after >= before:
                    break
            ids, seen = [], set()
            for f in folders:
                row = conn.execute(f"SELECT tvdb_id FROM {POOL_TVDB_CACHE_TABLE} WHERE folder_name = ?", (f,)).fetchone()
                tid = row['tvdb_id'] if row else None
                if tid and tid not in seen and get_profile_for_tvdb_id(conn, tid, allow_fetch=False) is None:
                    seen.add(tid)
                    ids.append(tid)

            def profile(tvdb_id):
                if time.monotonic() < deadline:
                    with closing(get_db()) as c:
                        get_profile_for_tvdb_id(c, tvdb_id, allow_fetch=True)
            _run_parallel(profile, ids[:400])
        log.info("Suggestion caches warmed.")
    except Exception as e:
        log.warning("Warming the suggestion caches failed: %s", e)
    finally:
        _warm_lock.release()


def warm_suggestion_caches_async(delay=0):
    """Runs warm_suggestion_caches on a background thread."""
    if not BACKGROUND_WARMING:
        return

    def run():
        if delay:
            time.sleep(delay)
        warm_suggestion_caches()
    threading.Thread(target=run, name='warm-suggestions', daemon=True).start()


def _build_suggestion_context(conn, today, leaving_ids):
    """Everything the suggestion scorer needs, gathered once per request:
    the resolved pool, what is on your schedule (minus the shows that are
    leaving it), what you finished and turned down, and your taste."""
    pool_shows = [n for n, _pool in list_pool_folders()]
    queued = {r['show_name'].lower() for r in conn.execute(
        f"SELECT show_name FROM {QUEUE_TABLE} WHERE triggered_at IS NULL").fetchall()}
    queued |= {r['name_key'] for r in conn.execute(f"SELECT name_key FROM {UP_NEXT_TABLE}").fetchall()}

    _prefetch_pool_lookups(conn, [f for f in pool_shows if f.lower() not in queued], POOL_RECOMMENDATION_SCAN_CAP)

    candidates, fetches, unindexed = [], 0, 0
    for folder in pool_shows:
        if folder.lower() in queued:
            continue
        if not _pool_folder_is_cached(conn, folder):
            if fetches >= POOL_RECOMMENDATION_SCAN_CAP:
                unindexed += 1
                continue
            fetches += 1
        candidate_tvdb_id = resolve_pool_folder_tvdb_id(conn, folder)
        if not candidate_tvdb_id:
            continue
        if not _genre_is_cached(conn, candidate_tvdb_id):
            if fetches >= POOL_RECOMMENDATION_SCAN_CAP:
                unindexed += 1
                continue
            fetches += 1
        data = get_genre_data_for_tvdb_id(conn, candidate_tvdb_id)
        candidates.append({'name': folder, 'tvdb_id': candidate_tvdb_id,
                           'genres': frozenset(data['genres']), 'poster_url': data['poster_url']})

    # "drama"/"comedy" sit on nearly every show; a genre counts as generic
    # once more than GENERIC_GENRE_THRESHOLD of the resolved pool carries it.
    pool_size = len(candidates) or 1
    counts = {}
    for c in candidates:
        for g in c['genres']:
            counts[g] = counts.get(g, 0) + 1
    generic = {g for g, n in counts.items() if n / pool_size > GENERIC_GENRE_THRESHOLD}
    for c in candidates:
        c['distinct'] = c['genres'] - generic
    by_name = {c['name'].lower(): c for c in candidates}

    shows = load_shows()
    lineup, taste_inputs = [], []
    for sh in shows:
        if not sh.get('tvdb_id'):
            continue
        try:
            g = frozenset(get_genre_data_for_tvdb_id(conn, sh['tvdb_id']).get('genres', []))
        except Exception as e:
            log.warning("Genres unavailable for '%s' while suggesting: %s", sh['show_name'], e)
            continue
        taste_inputs.append((g, 2.0 if sh['completed_at'] else (-0.5 if sh['paused'] else 1.0)))
        if sh['id'] in leaving_ids or sh['paused'] or sh['completed_at']:
            continue
        if g - generic:
            lineup.append(g - generic)

    # Shows you already watched to the end: they go back to the pool when
    # they finish, so without this they would be suggested straight away.
    watched = {}
    for r in conn.execute(f"SELECT show_name, MAX(occurred_at) AS at FROM {HISTORY_TABLE} "
                          f"WHERE action = 'graduated' GROUP BY show_name").fetchall():
        try:
            watched[r['show_name'].lower()] = (today - datetime.fromisoformat(r['at']).date()).days
        except (TypeError, ValueError):
            continue
    for name in watched:
        if name in by_name:
            taste_inputs.append((by_name[name]['genres'], 2.0))

    today_iso = today.isoformat()
    feedback = {r['name_key']: r for r in conn.execute(f"SELECT * FROM {SUGGESTION_FEEDBACK_TABLE}").fetchall()}
    hidden = {k for k, r in feedback.items() if r['dismissed_until'] and r['dismissed_until'] > today_iso}
    for k in hidden:
        if k in by_name:
            taste_inputs.append((by_name[k]['genres'], -1.0))
    affinity = _taste_affinity(taste_inputs, generic)

    marks = get_pool_marks(conn)
    eligible = []
    for c in candidates:
        key = c['name'].lower()
        if key in hidden:
            continue
        mk = marks.get(key, {})
        if key in watched and watched[key] <= SUGGEST_WATCHED_EXCLUDE_DAYS and not mk.get('rewatchable'):
            continue
        c['shortlisted'] = bool(mk.get('shortlist'))
        c['taste'] = (sum(affinity.get(g, 0.0) for g in c['distinct']) / len(c['distinct'])) if c['distinct'] else 0.0
        c['watched_before'] = key in watched and watched[key] <= SUGGEST_WATCHED_MEMORY_DAYS and not mk.get('rewatchable')
        fb = feedback.get(key)
        c['shown_weeks'] = fb['shown_weeks'] if fb else 0
        c['last_shown_week'] = fb['last_shown_week'] if fb else None
        eligible.append(c)

    return {
        'candidates': eligible, 'generic': generic, 'lineup': lineup, 'hidden': len(hidden),
        'unindexed': unindexed, 'pool_total': len(pool_shows), 'resolved': len(candidates),
        'pace': _weekly_pace(shows), 'theme': current_seasonal_theme(today), 'today': today,
        'this_week': f"{today.isocalendar()[0]}-{today.isocalendar()[1]:02d}",
        'feedback': feedback, 'enrich': {}, 'profile_fetches': 0, 'refining': set(),
    }


def _profile_is_fresh(row):
    if not row:
        return False
    age = (now_local() - datetime.fromisoformat(row['cached_at'])).days
    if not row['status'] and row['year'] is None:
        return age < 1                       # a failed lookup: try again tomorrow
    return age < (90 if row['status'] == 'ended' else 14)


def get_profile_for_tvdb_id(conn, tvdb_id, allow_fetch=True):
    """Airing status, first year, runtime and network for a series, cached.
    Returns a dict, or None when it is not cached and may not be fetched now."""
    row = conn.execute(f"SELECT * FROM {TVDB_PROFILE_CACHE_TABLE} WHERE tvdb_id = ?", (tvdb_id,)).fetchone()
    if _profile_is_fresh(row):
        return {'status': row['status'], 'year': row['year'], 'runtime': row['runtime'], 'network': row['network']}
    if not allow_fetch:
        return None
    profile, _err = tvdb_get_series_profile(tvdb_id)
    conn.execute(
        f"""INSERT INTO {TVDB_PROFILE_CACHE_TABLE} (tvdb_id, status, year, runtime, network, cached_at) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(tvdb_id) DO UPDATE SET status = excluded.status, year = excluded.year, runtime = excluded.runtime,
            network = excluded.network, cached_at = excluded.cached_at""",
        (tvdb_id, profile['status'], profile['year'], profile['runtime'], profile['network'], now_local().isoformat()))
    conn.commit()
    return profile


def _enrich_candidate(conn, ctx, c):
    """Episode count and TVDB profile for one candidate, memoised per request.
    Profile lookups beyond SUGGEST_PROFILE_FETCH_CAP wait for the next load."""
    hit = ctx['enrich'].get(c['name'])
    if hit is not None and not (hit['profile'] is None and ctx['profile_fetches'] < SUGGEST_PROFILE_FETCH_CAP):
        return hit
    if hit is None:
        found = find_pool_for(c['name'])
        episodes = count_video_files(os.path.join(found, c['name'])) if found else 0
    else:
        episodes = hit['episodes']
    profile = get_profile_for_tvdb_id(conn, c['tvdb_id'], allow_fetch=False)
    if profile is None and ctx['profile_fetches'] < SUGGEST_PROFILE_FETCH_CAP:
        ctx['profile_fetches'] += 1
        profile = get_profile_for_tvdb_id(conn, c['tvdb_id'], allow_fetch=True)
    if profile is None:
        ctx['refining'].add(c['name'])
    else:
        ctx['refining'].discard(c['name'])
    ctx['enrich'][c['name']] = {'episodes': episodes, 'profile': profile}
    return ctx['enrich'][c['name']]


def _enrichment_score(ctx, c, info, anchor):
    """Points from facts that need the disk or a TVDB profile."""
    pts, why = 0.0, []
    if info['episodes']:
        pts += _length_fit(info['episodes'] / ctx['pace'])
    p = info['profile']
    if p:
        if p['status'] == 'ended':
            pts += SUGGEST_ENDED_BONUS
            why.append('finished airing')
        elif p['status'] == 'continuing':
            pts -= SUGGEST_CONTINUING_PENALTY
        elif p['status'] == 'upcoming':
            pts -= 2 * SUGGEST_CONTINUING_PENALTY
        ap = anchor.get('profile')
        if ap and p['year'] and ap.get('year') and abs(p['year'] - ap['year']) <= 5:
            pts += SUGGEST_ERA_BONUS
        if ap and p['runtime'] and ap.get('runtime') and abs(p['runtime'] - ap['runtime']) <= 10:
            pts += SUGGEST_RUNTIME_BONUS
    return pts, why


def _plan_suggestions(conn, ctx, anchors):
    """Picks SUGGEST_LIST_SIZE shows for each anchor (a show that is ending)
    together, round by round. Every pick joins a virtual line-up, so the next
    pick - for the same show or another - avoids duplicating it, and nothing
    is offered twice. The last pick of each list is reserved for something
    different when a good contrast exists.

    anchors: [{'id', 'genres': set, 'profile': dict|None}]. Returns
    {anchor_id: [pick, ...]}."""
    today = ctx['today']
    lineup_sets = list(ctx['lineup'])
    virtual_union = set().union(*lineup_sets) if lineup_sets else set()
    crowd = {c['name']: max((len(c['distinct'] & l) / len(c['distinct'] | l) for l in lineup_sets if c['distinct']), default=0.0)
             for c in ctx['candidates']}
    claimed, results, seasonal_used = set(), {a['id']: [] for a in anchors}, {a['id']: 0 for a in anchors}

    for rnd in range(SUGGEST_LIST_SIZE):
        last = rnd == SUGGEST_LIST_SIZE - 1
        for a in anchors:
            # The season that counts is the one the new show will start in,
            # not today's: a Halloween pick for a show that finishes in
            # December would arrive after Halloween.
            theme = a['theme'] if 'theme' in a else ctx['theme']
            aset = set(a['genres'])
            scored = []
            for c in ctx['candidates']:
                if c['name'] in claimed:
                    continue
                matched = aset & c['genres']
                seasonal = _seasonal_hit(theme, c['name'], c['genres'])
                d = c['distinct']
                gap = len(d - virtual_union) / len(d) if d and lineup_sets else 0.0
                kind = 'match' if matched or (seasonal and theme['include_unmatched']) else 'contrast'
                if kind == 'contrast' and gap < SUGGEST_CONTRAST_MIN_GAP:
                    continue
                union_w = sum(1 if g in ctx['generic'] else 2 for g in aset | c['genres']) or 1
                related = SUGGEST_RELATED_WEIGHT * sum(1 if g in ctx['generic'] else 2 for g in matched) / union_w
                earlier = c['shown_weeks'] - (1 if c['last_shown_week'] == ctx['this_week'] else 0)
                score = (related + SUGGEST_TASTE_WEIGHT * c['taste'] + SUGGEST_GAP_BONUS * gap
                         + (theme['bonus'] * SUGGEST_SEASON_SCALE if seasonal else 0)
                         - SUGGEST_CROWD_PENALTY * crowd[c['name']]
                         - SUGGEST_FATIGUE_STEP * min(max(earlier, 0), SUGGEST_FATIGUE_MAX_WEEKS)
                         - (SUGGEST_WATCHED_PENALTY if c['watched_before'] else 0)
                         + (SUGGEST_SHORTLIST_BONUS if c.get('shortlisted') else 0)
                         + SUGGEST_JITTER * (_rotation_key(c['name'], today) % 1000) / 1000)
                scored.append({'c': c, 'score': score, 'kind': kind, 'seasonal': bool(seasonal),
                               'matched': matched, 'gap': gap})
            if not scored:
                continue
            want = 'contrast' if last and any(s['kind'] == 'contrast' for s in scored) else 'match'
            pool = [s for s in scored if s['kind'] == want] or scored
            if seasonal_used[a['id']] >= SEASONAL_MAX_SLOTS:
                pool = [s for s in pool if not s['seasonal']] or pool
            pool.sort(key=lambda s: -s['score'])
            _prefetch_profiles(conn, ctx, [s['c'] for s in pool[:SUGGEST_ENRICH_TOP]])
            for s in pool[:SUGGEST_ENRICH_TOP]:
                info = _enrich_candidate(conn, ctx, s['c'])
                s['info'] = info
                s['extra'], s['extra_why'] = _enrichment_score(ctx, s['c'], info, a)
            top = [s for s in pool[:SUGGEST_ENRICH_TOP]]
            best = max(top, key=lambda s: s['score'] + s['extra'])
            c = best['c']
            claimed.add(c['name'])
            if best['seasonal']:
                seasonal_used[a['id']] += 1
            new_genres = sorted(c['distinct'] - virtual_union) if lineup_sets else []
            why = []
            if best['kind'] == 'contrast':
                why.append('something different' + (': ' + ', '.join(new_genres[:2]) if new_genres else ''))
            else:
                if best['matched']:
                    ordered = sorted(best['matched'], key=lambda g: (g in ctx['generic'], g))
                    why.append('shares ' + ', '.join(ordered[:2]))
                if new_genres:
                    why.append('adds ' + ', '.join(new_genres[:2]) + ' to your week')
            why += best['extra_why']
            if c['taste'] > 0.4:
                why.append('fits what you watch')
            matched_sorted = sorted(best['matched'] - ctx['generic']) + sorted(best['matched'] & ctx['generic'])
            results[a['id']].append({
                'name': c['name'], 'genres': sorted(c['genres']), 'matched_genres': matched_sorted,
                'poster_url': c['poster_url'], 'season': theme['label'] if best['seasonal'] else None,
                'kind': best['kind'], 'new_genres': new_genres,
                'episodes': best['info']['episodes'] or None,
                'status': (best['info']['profile'] or {}).get('status') or None,
                'why': why,
            })
            lineup_sets.append(c['distinct'])
            virtual_union |= c['distinct']
            for other in ctx['candidates']:
                if other['distinct'] and c['distinct']:
                    j = len(other['distinct'] & c['distinct']) / len(other['distinct'] | c['distinct'])
                    if j > crowd[other['name']]:
                        crowd[other['name']] = j
    return results


def _suggestion_start_date(sh, profile, today):
    """When a show queued after `sh` would begin: once `sh` has finished and
    left (straight away if TVDB says it has ended, otherwise after the
    cooldown wait). A show already cooling down starts when that wait is over.
    Falls back to today when the end can't be worked out."""
    if sh.get('completed_at'):
        return max(today, cooldown_graduation_date(sh['completed_at']) or today)
    end = sh.get('estimated_end')
    if not end:
        return today
    ended = bool(profile) and profile.get('status') == 'ended'
    return max(today, end + (timedelta(0) if ended else timedelta(days=get_cooldown_grace_days())))


def _suggestion_anchors(conn, shows_by_id, ids, today=None):
    """Anchor dicts (genres + TVDB profile) for the given show ids, skipping
    any without a TVDB link or genres."""
    out = []
    for sid in ids:
        sh = shows_by_id.get(sid)
        if not sh or not sh.get('tvdb_id'):
            continue
        genres = get_genre_data_for_tvdb_id(conn, sh['tvdb_id'])['genres']
        if not genres:
            continue
        profile = get_profile_for_tvdb_id(conn, sh['tvdb_id'], allow_fetch=False)
        starts = _suggestion_start_date(sh, profile, today or today_local())
        out.append({'id': sid, 'genres': set(genres), 'profile': profile,
                    'starts': starts, 'theme': current_seasonal_theme(starts)})
    return out


def get_recommendations_for_show(show_id, today=None):
    """The recommendation logic behind /api/recommendations/<id>: shows from
    your pool (never TVDB's wider catalog) ranked for the show on this page.

    A pick scores: how related it is to this show (share of genres in
    common), how well it fits what you have finished and turned down, how
    much it adds to - or duplicates - the rest of your week, whether the
    series has ended and finishes at your pace, and a seasonal nudge, minus
    fatigue for having been shown week after week. Shows you finished in the
    last year, turned down, or have queued are left out.

    Picks are made one at a time, each joining a virtual line-up, so a list
    is varied rather than five of the same. When the show is one of several
    ending soon with nothing queued, all their lists are planned together:
    nothing is offered twice and the lists complement each other.

    Returns {'status': 'ok', 'anchor_genres', 'recommendations': [{'name',
    'genres', 'matched_genres', 'poster_url', 'season', 'kind', 'why',
    'episodes', 'status', 'new_genres'}], 'season', 'scanned', 'pool_total',
    'unindexed', 'refining', 'dismissed', 'planned_with'} or {'status':
    'no_tvdb_link' | 'no_genres' | 'not_found', 'message'}."""
    today = today or today_local()
    with closing(get_db()) as conn:
        show = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
        if not show:
            return {'status': 'not_found', 'message': 'Show not found.'}
        tvdb_id = show['tvdb_id'] if 'tvdb_id' in show.keys() else None
        if not tvdb_id:
            return {'status': 'no_tvdb_link',
                    'message': "use 'link poster' (from the dashboard's more menu, on this show) to get genre-based recommendations."}
        anchor_genres = get_genre_data_for_tvdb_id(conn, tvdb_id)['genres']
        if not anchor_genres:
            return {'status': 'no_genres',
                    'message': "TVDB doesn't list any genres for this show, so nothing to match against yet."}

        shows_by_id = {sh['id']: sh for sh in load_shows()}
        ending_ids = [e['id'] for e in shows_ending_without_successor()]
        plan_ids = ending_ids if show_id in ending_ids else [show_id]
        anchors = _suggestion_anchors(conn, shows_by_id, plan_ids, today)
        if show_id not in {a['id'] for a in anchors}:
            anchors = _suggestion_anchors(conn, shows_by_id, [show_id], today)
            plan_ids = [show_id]

        ctx = _build_suggestion_context(conn, today, set(plan_ids))
        results = _plan_suggestions(conn, ctx, anchors)
        picks = results.get(show_id, [])
        this_anchor = next((a for a in anchors if a['id'] == show_id), {})

        # Remember what was shown, once per show per week (fatigue).
        week = ctx['this_week']
        for r in picks:
            key = r['name'].lower()
            row = ctx['feedback'].get(key)
            if row is None:
                conn.execute(f"INSERT INTO {SUGGESTION_FEEDBACK_TABLE} (name_key, show_name, shown_weeks, last_shown_week) VALUES (?, ?, 1, ?)",
                             (key, r['name'], week))
            elif row['last_shown_week'] != week:
                conn.execute(f"UPDATE {SUGGESTION_FEEDBACK_TABLE} SET shown_weeks = shown_weeks + 1, last_shown_week = ? WHERE name_key = ?",
                             (week, key))
        conn.commit()

        return {
            'status': 'ok',
            'anchor_genres': sorted(anchor_genres),
            'recommendations': picks,
            'dismissed': ctx['hidden'],
            'planned_with': len(anchors) - 1 if len(anchors) > 1 else 0,
            'season': (this_anchor['theme'] or {}).get('label') if this_anchor.get('theme') else None,
            'starts': this_anchor['starts'].isoformat() if this_anchor.get('starts') else None,
            'scanned': ctx['resolved'],
            'pool_total': ctx['pool_total'],
            'unindexed': ctx['unindexed'],
            'refining': len(ctx['refining']),
        }


def shows_ending_without_successor(days=21, shows=None):
    """Active shows that have finished, or will within `days`, with nothing
    queued to follow them. Returns [{'id', 'name', 'state', 'ends'}] where
    state is 'finished' (in cooldown) or 'finishing' and ends is an ISO date
    or None."""
    horizon = today_local() + timedelta(days=days)
    with closing(get_db()) as conn:
        covered = {r['trigger_show_id'] for r in conn.execute(
            f"SELECT trigger_show_id FROM {QUEUE_TABLE} WHERE trigger_type = 'after_show' "
            f"AND triggered_at IS NULL AND trigger_show_id IS NOT NULL").fetchall()}
    out = []
    for sh in (shows if shows is not None else load_shows()):
        if sh['paused'] or sh['id'] in covered:
            continue
        end = sh.get('estimated_end')
        if sh['completed_at']:
            out.append({'id': sh['id'], 'name': sh['show_name'], 'state': 'finished', 'ends': None})
        elif end and end <= horizon:
            out.append({'id': sh['id'], 'name': sh['show_name'], 'state': 'finishing', 'ends': end.isoformat()})
    return sorted(out, key=lambda x: (x['state'] != 'finished', x['ends'] or '', x['name'].lower()))


def parse_discord_webhook(url):
    """Extracts (webhook_id, webhook_token) from a Discord webhook URL, or
    None if the URL isn't a recognizable Discord webhook. Needed because
    editing a message (rather than just posting a new one) requires calling
    the Discord API directly with these two values."""
    if not url:
        return None
    match = re.match(r'^https://discord(?:app)?\.com/api/webhooks/(\d+)/([^/?\s]+)', url.strip())
    if not match:
        return None
    return match.group(1), match.group(2)


def build_next_up_events(weeks_ahead=3, shows=None):
    """Returns just the single next scheduled event (drip/cooldown/graduate)
    for each active show, rather than the full multi-week projection used by
    the /schedule page - this is 'what's coming up next and when' per show.
    A 3-week horizon is plenty: even a show mid-cooldown only needs two more
    release-day occurrences to reach 'graduate', so this avoids computing
    the full remaining-episode projection that project_schedule would do for
    a much longer window (the /schedule page's own default is 6 weeks and is
    unaffected - it's passed explicitly there).

    `shows`: forwarded to project_schedule - pass an already-loaded list to
    avoid a second load_shows() pass (see project_schedule's docstring)."""
    next_by_show = {}
    for ev in project_schedule(weeks_ahead=weeks_ahead, shows=shows):
        if ev['show_name'] not in next_by_show:
            next_by_show[ev['show_name']] = ev
    return sorted(next_by_show.values(), key=lambda e: (e['date'], e['show_name']))


def build_schedule_embed():
    """Builds the Discord embed payload representing the current drip
    schedule - one line per show showing what's dripping next and when."""
    events = build_next_up_events()
    paused_shows = [s['show_name'] for s in load_shows() if s['paused']]

    lines = []
    for ev in events:
        emoji = DISCORD_ACTION_EMOJI.get(ev['action'], '•')
        when = ev['date'].strftime('%a %b %d')
        lines.append(f"{emoji} **{ev['show_name']}** — {ev['detail']} ({when})")
    for name in paused_shows:
        lines.append(f"⏸️ **{name}** — paused")

    description = "\n".join(lines) if lines else "Nothing currently scheduled."

    return {
        "embeds": [{
            "title": "📅 Unbinge Schedule",
            "description": description[:4096],
            "color": 0x5865F2,
            "timestamp": datetime.now(dt_timezone.utc).isoformat(),
            "footer": {"text": "Updates automatically as the schedule changes"},
        }]
    }


def sync_discord_schedule_message():
    """Keeps a single Discord message up to date with the current drip
    schedule, editing it in place rather than posting a new message every
    time something changes. Posts a fresh message (and remembers its id) the
    first time, or if the previously-stored message was deleted out from
    under it.

    Returns a small {'status': 'ok'|'skipped'|'error', 'detail': str} dict
    describing what happened. Internal callers (the drip job, promote/edit/
    delete, etc.) fire this and ignore the return value - a Discord failure
    should never interrupt whatever triggered the sync. The manual
    /api/sync-discord-schedule route uses the return value to give real
    feedback instead of a blind 'success'."""
    webhook_url = get_setting('discord_webhook_url', '').strip()
    parsed = parse_discord_webhook(webhook_url)
    if not parsed:
        if webhook_url:
            detail = "That doesn't look like a Discord webhook URL (expected https://discord.com/api/webhooks/...)."
            log.warning("Discord schedule sync skipped: %s", detail)
            return {'status': 'error', 'detail': detail}
        return {'status': 'skipped', 'detail': 'No Discord webhook URL configured.'}

    webhook_id, webhook_token = parsed
    payload = build_schedule_embed()
    message_id = get_setting('schedule_message_id', '').strip()

    try:
        if message_id:
            resp = requests.patch(
                f"https://discord.com/api/webhooks/{webhook_id}/{webhook_token}/messages/{message_id}",
                json=payload, timeout=10
            )
            if resp.status_code == 404:
                message_id = ''  # stored message was deleted - recreate below
            else:
                resp.raise_for_status()
                return {'status': 'ok', 'detail': 'Existing Discord message updated.'}

        resp = requests.post(
            f"https://discord.com/api/webhooks/{webhook_id}/{webhook_token}",
            params={'wait': 'true'}, json=payload, timeout=10
        )
        resp.raise_for_status()
        new_id = resp.json().get('id')
        if new_id:
            set_setting('schedule_message_id', new_id)
        return {'status': 'ok', 'detail': 'Posted a new Discord message.'}
    except Exception as e:
        log.warning("Discord schedule sync failed (non-fatal): %s", e)
        return {'status': 'error', 'detail': str(e)}


def sync_discord_schedule_message_async():
    """Fire-and-forget wrapper around sync_discord_schedule_message() for use
    inside Flask request handlers (promote/edit/pause/delete/settings-save)
    and app startup, so a slow or unreachable Discord endpoint can't stall
    the HTTP response or the app's boot. Runs on its own daemon thread; any
    error is already caught and logged inside sync_discord_schedule_message
    itself, so there's nothing to propagate back here.

    The scheduled drip job calls sync_discord_schedule_message() directly
    instead - it already runs on the scheduler's own background thread, so
    there's no request to block, and running it inline there keeps it
    simple. The manual 'Sync Now' button also calls the synchronous version
    directly, since that click is explicitly asking to wait for a real
    result."""
    threading.Thread(target=sync_discord_schedule_message, daemon=True).start()


def parse_release_days(raw):
    """Parses a comma-separated day-number string ('0,3') into a sorted list
    of ints. Tolerant of the legacy single-value format."""
    if not raw:
        return []
    try:
        return sorted({int(x) for x in str(raw).split(',') if x.strip() != ''})
    except ValueError:
        return []


def parse_tags(raw):
    """'anime, kids' -> ['anime', 'kids']. Trims whitespace, drops empties,
    de-duplicates case-insensitively while preserving the first casing seen."""
    if not raw:
        return []
    seen, out = set(), []
    for t in raw.split(','):
        t = t.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def format_release_days(raw):
    days = parse_release_days(raw)
    names = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri", 5: "Sat", 6: "Sun"}
    return ", ".join(names[d] for d in days) if days else "—"


def next_occurrence(from_date, days_list, inclusive=True):
    """Returns the next date >= (or >, if inclusive=False) from_date whose
    weekday is in days_list."""
    if not days_list:
        return None
    for offset in range(0 if inclusive else 1, 8):
        candidate = from_date + timedelta(days=offset)
        if candidate.weekday() in days_list:
            return candidate
    return None


PLAN_MODES = ('per_drop', 'days', 'balanced')


def _circular_gap(a, b):
    d = abs(a - b)
    return min(d, 7 - d)


def _days_with_added(base_days, count, load):
    """base_days plus `count` more weekdays, each chosen to sit as far from
    the days already picked as possible (so extra days spread through the
    week rather than bunching up), preferring the weekday with the fewest of
    your other shows on it. Returns the sequence of day-lists, one per step,
    starting with base_days itself."""
    days = sorted(set(base_days))
    steps = [list(days)]
    for _ in range(count):
        candidates = [d for d in range(7) if d not in days]
        if not candidates:
            break
        best = max(candidates, key=lambda d: (
            min((_circular_gap(d, x) for x in days), default=7), -load.get(d, 0), -d))
        days = sorted(days + [best])
        steps.append(list(days))
    return steps


def _plan_finish(remaining, days, per_drop, ran_today):
    return estimate_end_date(remaining, per_drop, ",".join(str(d) for d in days), ran_today)


def plan_per_drop(remaining, target, days, per_drop, ran_today=False):
    """Same release days, the smallest batch size (never below the current
    one) that finishes on or before target. (days, per_drop) or None."""
    if not days:
        return None
    for p in range(max(1, per_drop), max(1, remaining) + 1):
        end = _plan_finish(remaining, days, p, ran_today)
        if end and end <= target:
            return list(days), p
    return None


def plan_more_days(remaining, target, days, per_drop, load, ran_today=False):
    """Same batch size, the fewest extra release days that finish on or
    before target. (days, per_drop) or None if even seven days a week isn't
    enough."""
    if not days:
        return None
    for step_days in _days_with_added(days, 7 - len(days), load):
        end = _plan_finish(remaining, step_days, per_drop, ran_today)
        if end and end <= target:
            return step_days, per_drop
    return None


def plan_balanced(remaining, target, days, per_drop, load, ran_today=False):
    """Whichever mix of extra days and bigger batches finishes in time with
    the fewest episodes per week - the gentlest overall. (days, per_drop) or
    None."""
    if not days:
        return None
    best = None
    for step_days in _days_with_added(days, 7 - len(days), load):
        for p in range(max(1, per_drop), max(1, remaining) + 1):
            end = _plan_finish(remaining, step_days, p, ran_today)
            if end and end <= target:
                key = (p * len(step_days), p, len(step_days))
                if best is None or key < best[0]:
                    best = (key, step_days, p)
                break  # larger p only adds load for this day-count
    return (best[1], best[2]) if best else None


def plan_for_mode(mode, remaining, target, days, per_drop, load, ran_today=False):
    if mode == 'per_drop':
        return plan_per_drop(remaining, target, days, per_drop, ran_today)
    if mode == 'days':
        return plan_more_days(remaining, target, days, per_drop, load, ran_today)
    if mode == 'balanced':
        return plan_balanced(remaining, target, days, per_drop, load, ran_today)
    return None


def build_plan_options(remaining, target, days, per_drop, load, ran_today=False):
    """The schedules offered for a finish-by date. If the current schedule
    already makes it, that's the only option; otherwise up to three ways to
    catch up. Returns a list of {key, label, days, per_drop, end}."""
    def entry(key, label, plan):
        d, p = plan
        return {'key': key, 'label': label, 'days': d, 'per_drop': p,
                'end': _plan_finish(remaining, d, p, ran_today)}

    current_end = _plan_finish(remaining, days, per_drop, ran_today)
    if current_end and current_end <= target:
        return [entry('hold', 'keep the schedule as it is', (list(days), per_drop))]

    options, seen = [], set()
    for key, label, plan in (
        ('per_drop', 'same days, bigger batches', plan_per_drop(remaining, target, days, per_drop, ran_today)),
        ('days', 'same batch size, more days', plan_more_days(remaining, target, days, per_drop, load, ran_today)),
        ('balanced', 'a bit of both (gentlest overall)', plan_balanced(remaining, target, days, per_drop, load, ran_today)),
    ):
        if not plan:
            continue
        sig = (tuple(plan[0]), plan[1])
        if sig in seen:
            continue
        seen.add(sig)
        options.append(entry(key, label, plan))
    return options


def weekday_load(exclude_show_id=None):
    """How many of your other shows release on each weekday."""
    load = {d: 0 for d in range(7)}
    for s in load_shows():
        if exclude_show_id is not None and s['id'] == exclude_show_id:
            continue
        for d in parse_release_days(s['release_days']):
            load[d] += 1
    return load


def normalize_target_plan(target_raw, mode_raw):
    """Form values -> (target_iso, plan_mode), both None when there's no
    usable target. 'hold' (the schedule already made the date) is kept as
    'balanced', the gentlest dial, in case the show later falls behind."""
    target = parse_target_date(target_raw)
    if not target:
        return None, None
    mode = 'balanced' if mode_raw in (None, '', 'hold') else mode_raw
    if mode not in PLAN_MODES:
        mode = 'balanced'
    return target.isoformat(), mode


def parse_target_date(raw):
    """A YYYY-MM-DD string -> date, or None for blank/invalid."""
    try:
        return date.fromisoformat((raw or '').strip())
    except ValueError:
        return None


def get_cooldown_grace_days():
    """Minimum days a finished show sits in cooldown before it may graduate
    back to the pool. A show that's still airing on its own schedule (weekly,
    say) can gain episodes after the vault first runs dry; graduating after a
    single release cycle - one day for a daily show - would send it back to the
    pool before those episodes arrive."""
    try:
        return max(0, int(get_setting('cooldown_grace_days', '7') or 7))
    except (TypeError, ValueError):
        return 7


def cooldown_graduation_date(completed_at_iso):
    """Earliest date a show whose cooldown began at completed_at_iso may
    graduate, or None if the timestamp is unreadable (callers treat that as
    'no extra wait')."""
    try:
        started = datetime.fromisoformat(completed_at_iso).date()
    except (TypeError, ValueError):
        return None
    return started + timedelta(days=get_cooldown_grace_days())


def estimate_end_date(remaining_episodes, episodes_per_drop, release_days_raw, ran_today=False):
    """Date the last remaining episode will drip, from the drip schedule
    alone (remaining episodes / episodes per drop / release weekdays).
    Returns a date, or None when there's nothing left or no release day set.
    It ignores episodes Sonarr hasn't delivered yet, so it moves later if the
    show gains episodes. ran_today skips today's slot when today's drip has
    already happened."""
    days = parse_release_days(release_days_raw)
    if remaining_episodes <= 0 or not days:
        return None
    per_drop = max(1, int(episodes_per_drop or 1))
    drops = -(-remaining_episodes // per_drop)
    d = next_occurrence(today_local(), days, inclusive=not ran_today)
    for _ in range(drops - 1):
        d = next_occurrence(d, days, inclusive=False)
    return d


def safe_get(row, key, default=None):
    """Coalesces a NULL column value to a default.

    This used to also guard against KeyError/IndexError for a column
    that might not exist on the row at all, back when the schema was
    patched together with ad-hoc ALTER TABLE checks. Now that migrations give
    every row a complete, migration-guaranteed set of columns (every call
    site here queries with SELECT *), that guard can never actually fire -
    the column is always present. What's left, and still genuinely useful,
    is defaulting a column that's NULL because it was added via ALTER TABLE
    to a database that already had rows, and nothing ever backfilled it
    (poster_url and tvdb_id on shows added before TVDB linking existed, for example)."""
    val = row[key]
    return val if val is not None else default


def reconcile_show_paths():
    """Self-heal step run on every startup (and available on-demand). For
    each show, checks whether vault_path/plex_path match the current
    convention (VAULT_DIR/PLEX_BASE_DIR + show name). If they don't, but the
    conventional path actually exists on disk, the DB is repointed to it
    automatically. This fixes shows left with stale paths from an older
    version of the app, and makes future config changes (renaming the vault
    or Plex folder, moving to a new drive, etc.) self-correcting on restart
    instead of requiring manual DB surgery per show.

    Returns a list of {show_name, field, old, new} repair records for
    anything that was changed."""
    repairs = []
    conn = get_db()
    try:
        rows = conn.execute(f"SELECT * FROM {TABLE_NAME}").fetchall()
        for row in rows:
            show = dict(row)
            expected_vault = os.path.join(VAULT_DIR, show['show_name'])
            expected_plex = os.path.join(PLEX_BASE_DIR, show['show_name'])
            updates = {}

            if show['vault_path'] != expected_vault:
                if os.path.isdir(expected_vault):
                    updates['vault_path'] = expected_vault
                elif not os.path.isdir(show['vault_path']):
                    log.warning(
                        "'%s': neither its recorded vault path (%s) nor the "
                        "expected path (%s) exist on disk - needs manual attention.",
                        show['show_name'], show['vault_path'], expected_vault
                    )

            if show['plex_path'] != expected_plex:
                if os.path.isdir(expected_plex):
                    updates['plex_path'] = expected_plex
                elif not os.path.isdir(show['plex_path']):
                    log.warning(
                        "'%s': neither its recorded Plex path (%s) nor the "
                        "expected path (%s) exist on disk - needs manual attention.",
                        show['show_name'], show['plex_path'], expected_plex
                    )

            if updates:
                for field, new_val in updates.items():
                    repairs.append({'show_name': show['show_name'], 'field': field, 'old': show[field], 'new': new_val})
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(f"UPDATE {TABLE_NAME} SET {set_clause} WHERE id = ?", (*updates.values(), show['id']))
                log.info("Repaired path(s) for '%s': %s", show['show_name'], updates)

        if repairs:
            conn.commit()
    finally:
        conn.close()
    for r in repairs:
        if r['field'] == sonarr_target_field():
            sync_sonarr_path_async(None, r['show_name'], None, r['old'], r['new'])
    return repairs


def load_shows(sort='name'):
    """Reads active show records from the SQLite database.

    sort controls ordering:
      'name'   - alphabetical (default - unchanged behavior for existing
                 callers like project_schedule/build_schedule_embed, which
                 don't care about order).
      'day'    - by earliest configured release weekday, Monday first
                 through Sunday last (a show with multiple release days
                 sorts by whichever comes first in the week).
      'status' - Active shows first, then those in cooldown, then paused.
    Ties always fall back to show name."""
    try:
        # One connection for the whole page: the per-show dripped/excluded
        # lookups below used to open (and set up) a fresh connection each.
        ep_conn = get_db()
        try:
            rows = ep_conn.execute(f"SELECT * FROM {TABLE_NAME} ORDER BY show_name COLLATE NOCASE").fetchall()
            shows_list = _build_show_records(ep_conn, rows)
        finally:
            ep_conn.close()
        return _sort_shows(shows_list, sort)
    except Exception as e:
        log.error("Exception while loading shows: %s", e)
        return []


def _build_show_records(ep_conn, rows):
    """The per-show half of load_shows: turns database rows into display
    records, scanning each show's vault folder once."""
    shows_list = []
    for r in rows:
        release_days_raw = safe_get(r, 'release_days', None) or str(safe_get(r, 'release_day', '0'))
        show_id = safe_get(r, 'id', 0)

        # "Episode 20 of 22 - 2 left" is far more useful than the
        # bare "Season 01 - Episode 20" the dashboard showed before, which
        # also displayed as the confusing "Episode 00" for any show that
        # hadn't started yet. The folder is scanned once here and the
        # result is handed on to project_schedule (see '_remaining_files').
        dripped = get_dripped_set(ep_conn, show_id)
        excluded = get_excluded_set(ep_conn, show_id)
        vault_path = safe_get(r, 'vault_path', '')
        remaining_files = remaining_episode_files(vault_path, dripped, excluded)
        remaining_tags = {(e['season'], e['episode']) for e in remaining_files}
        episodes_dripped = len(dripped)
        episodes_remaining = len(remaining_tags)

        shows_list.append({
            'id': show_id,
            # Private cache of this show's already-computed dripped/excluded
            # sets, so a caller that also needs the schedule projection
            # (project_schedule) doesn't have to re-run these two queries
            # per show - see project_schedule's `shows` param. Leading
            # underscore keeps these out of anything that treats a show
            # dict as a clean serializable record.
            '_dripped_set': dripped,
            '_excluded_set': excluded,
            # The scan result for this show's vault folder, so the schedule
            # projection doesn't walk the same directory a second time.
            '_remaining_files': remaining_files,
            'show_name': safe_get(r, 'show_name', 'Unknown'),
            'vault_path': vault_path,
            'plex_path': safe_get(r, 'plex_path', ''),
            'release_day': str(safe_get(r, 'release_day', '0')),
            'release_days': release_days_raw,
            'release_days_display': format_release_days(release_days_raw),
            'current_season': safe_get(r, 'current_season', 1),
            'current_episode': safe_get(r, 'current_episode', 0),
            'episodes_per_drop': safe_get(r, 'episodes_per_drop', 1),
            'episodes_dripped': episodes_dripped,
            'episodes_remaining': episodes_remaining,
            'episodes_total': episodes_dripped + episodes_remaining,
            'estimated_end': (
                None if (safe_get(r, 'paused', 0) or safe_get(r, 'completed_at', None))
                else estimate_end_date(
                    episodes_remaining, safe_get(r, 'episodes_per_drop', 1), release_days_raw,
                    ran_today=(safe_get(r, 'last_run_date', None) == today_local().isoformat()),
                )
            ),
            'poster_url': safe_get(r, 'poster_url', None),
            'tags': parse_tags(safe_get(r, 'tags', '')),
            'tvdb_id': safe_get(r, 'tvdb_id', None),
            'completed_at': safe_get(r, 'completed_at', None),
            'paused': bool(safe_get(r, 'paused', 0)),
            'target_end_date': safe_get(r, 'target_end_date', None),
            'plan_mode': safe_get(r, 'plan_mode', None),
        })

    return shows_list


def _sort_shows(shows_list, sort):
    """Orders show records for display (see load_shows for the options)."""
    if sort == 'day':
        def day_key(s):
            days = parse_release_days(s['release_days'])
            return (min(days) if days else 7, s['show_name'].lower())
        shows_list.sort(key=day_key)
    elif sort == 'status':
        def status_rank(s):
            if s['paused']:
                return 2
            if s['completed_at']:
                return 1
            return 0
        shows_list.sort(key=lambda s: (status_rank(s), s['show_name'].lower()))
    # 'name' (and any unrecognized value) keeps the alphabetical order
    # the SQL query above already produced.
    return shows_list


# ---------------------------------------------------------------------------
# Filesystem helpers
# ---------------------------------------------------------------------------
# Walking every show's vault folder is the dominant cost of loading a page -
# the dashboard, pool, schedule, stats and Up Next all need the same listing,
# and on a Windows drive mounted into Docker each directory read is slow. The
# listing is remembered briefly and thrown away whenever Unbinge itself
# changes anything (any POST/PUT/DELETE, and around each drip run), so the
# only way to see something stale is a file that Sonarr or you added by hand
# in the last half minute.
SCAN_CACHE_TTL_SECONDS = 0 if os.environ.get('UNBINGE_TESTING') == '1' else 30
_scan_cache = {}


def invalidate_scan_cache():
    _scan_cache.clear()


def scan_episode_files(root_dir):
    """Recursively walks root_dir and returns every file whose name matches
    an SxxExx pattern, sorted by (season, episode, relative path).
    Any file sharing an episode's SxxExx tag (subtitles, nfo, etc.) is
    included automatically so it travels with its video file.
    Results are cached briefly (see SCAN_CACHE_TTL_SECONDS); callers get their
    own copy of each entry."""
    if SCAN_CACHE_TTL_SECONDS > 0:
        hit = _scan_cache.get(root_dir)
        if hit and time.monotonic() - hit[0] < SCAN_CACHE_TTL_SECONDS:
            return [dict(e) for e in hit[1]]
    results = _scan_episode_files_uncached(root_dir)
    if SCAN_CACHE_TTL_SECONDS > 0:
        if len(_scan_cache) > 2000:
            _scan_cache.clear()
        _scan_cache[root_dir] = (time.monotonic(), [dict(e) for e in results])
    return results


def _scan_episode_files_uncached(root_dir):
    results = []
    if not os.path.isdir(root_dir):
        return results

    for dirpath, _dirs, filenames in os.walk(root_dir):
        # relpath once per directory rather than once per file - it is the
        # slowest call in this loop and every file in a directory shares it.
        rel_dir = os.path.relpath(dirpath, root_dir)
        for fname in filenames:
            tags = extract_episode_tags(fname)
            if not tags:
                continue
            abs_path = os.path.join(dirpath, fname)
            rel_path = fname if rel_dir == '.' else os.path.join(rel_dir, fname)
            # One entry per tag, not per file. A double-episode file produces
            # two entries sharing the same abs_path/rel_path - group_by_file
            # (used by compute_next_batch) is what recombines them into a
            # single move when it matters, but every OTHER consumer of this
            # list (api_inspect's counts, the dripped-episode set, the
            # schedule projection) wants one row per episode regardless of
            # how many episodes share a file, so the per-tag shape is kept
            # here rather than nested.
            for season, episode in tags:
                results.append({
                    'season': season,
                    'episode': episode,
                    'abs_path': abs_path,
                    'rel_path': rel_path,
                })

    results.sort(key=lambda e: (e['season'], e['episode'], e['rel_path']))
    return results


VIDEO_EXTENSIONS = {'.mkv', '.mp4', '.avi', '.mov', '.m4v', '.wmv', '.ts', '.webm'}


def find_unmatched_files(root_dir):
    """Video files in root_dir that extract_episode_tags() can't parse at
    all - Sonarr's 'Manual Import' problem. These are invisible to the
    whole drip pipeline today: not counted, not shown, not moved, just
    silently ignored. Only files with a recognized video extension are
    considered, so posters/nfo/etc. in the same folder aren't flagged as
    'unmatched episodes' when they were never meant to be one."""
    unmatched = []
    if not os.path.isdir(root_dir):
        return unmatched
    for dirpath, _dirs, filenames in os.walk(root_dir):
        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in VIDEO_EXTENSIONS:
                continue
            if extract_episode_tags(fname):
                continue
            abs_path = os.path.join(dirpath, fname)
            unmatched.append({'rel_path': os.path.relpath(abs_path, root_dir), 'abs_path': abs_path})
    return unmatched


def manually_match_episode(abs_path, season, episode):
    """Renames a file to insert a standard SxxExx tag, so normal scanning
    picks it up from then on. This is Sonarr's Manual Import, done via
    rename rather than a permanent override table - once the filename
    itself carries the tag, every existing function (scan_episode_files,
    compute_next_batch, the episode grid) already understands it with no
    special-casing needed anywhere else.

    Inserts the tag before the extension: 'Some File.mkv' becomes
    'Some File - S02E07.mkv'. Returns the new absolute path."""
    directory, filename = os.path.split(abs_path)
    name, ext = os.path.splitext(filename)
    new_filename = f"{name} - S{season:02d}E{episode:02d}{ext}"
    new_path = os.path.join(directory, new_filename)
    if os.path.exists(new_path):
        raise FileExistsError(f"'{new_filename}' already exists in that folder")
    os.rename(abs_path, new_path)
    return new_path


def move_file_preserving_structure(abs_src, rel_path, dest_root):
    """Moves a single file into dest_root, preserving its relative
    subfolder structure (e.g. 'Season 01/...')."""
    dest_path = os.path.join(dest_root, rel_path)
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    shutil.move(abs_src, dest_path)
    return dest_path


def copy_sibling_metadata(src_dir, dest_dir):
    """Copies non-episode files (posters, nfo, fanart, .plexmatch, etc.) that
    live alongside episode files in src_dir into dest_dir, so Plex has proper
    artwork/metadata for a show or season as soon as its first episode drips.
    Copies rather than moves (cheap, idempotent, skip-if-already-present) so
    re-running this for later episodes in the same folder is harmless."""
    if not os.path.isdir(src_dir):
        return
    os.makedirs(dest_dir, exist_ok=True)
    for fname in os.listdir(src_dir):
        src_path = os.path.join(src_dir, fname)
        if not os.path.isfile(src_path):
            continue
        if extract_episode_tags(fname):
            continue  # episode files are handled by the main move step
        dest_path = os.path.join(dest_dir, fname)
        if os.path.exists(dest_path):
            continue
        try:
            shutil.copy2(src_path, dest_path)
        except Exception as e:
            log.warning("Could not copy metadata file '%s': %s", src_path, e)


def remove_empty_dirs(root_dir):
    """Cleans up now-empty directories left behind after files are moved out."""
    if not os.path.isdir(root_dir):
        return
    for dirpath, dirnames, filenames in os.walk(root_dir, topdown=False):
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass


def format_bytes_human(n):
    """1234567 -> '1.2 MB'. Used in disk-space warnings and the config
    backup download name."""
    if n is None:
        return 'unknown'
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != 'B' else f"{n} B"
        n /= 1024
    return f"{n:.1f} PB"


def count_files(root_dir):
    """Total file count under root_dir, or 0 if it doesn't exist. Used to
    record in history how much was actually moved by a delete or graduation,
    so the log says 'returned 14 file(s)' rather than just 'deleted'."""
    if not os.path.isdir(root_dir):
        return 0
    return sum(len(files) for _dir, _subdirs, files in os.walk(root_dir))


# Walking a big pool folder by folder is the slowest thing the pool page does
# (especially over a network share), and the counts barely change, so they are
# remembered for a minute.
VIDEO_COUNT_TTL_SECONDS = 60
_video_count_cache = {}


VIDEO_PREFETCH_WORKERS = 1 if os.environ.get('UNBINGE_TESTING') == '1' else 8


def prefetch_video_counts(paths):
    """Counts the folders that are not remembered yet, several at once. The
    pool page needs one count per folder, and each is a wait on the disk, so
    doing them side by side turns hundreds of waits into a few dozen."""
    now = time.monotonic()
    todo = []
    for p in paths:
        hit = _video_count_cache.get(p)
        if not hit or now - hit[0] >= VIDEO_COUNT_TTL_SECONDS:
            todo.append(p)
    if len(todo) < 8 or VIDEO_PREFETCH_WORKERS < 2:
        return
    with ThreadPoolExecutor(max_workers=VIDEO_PREFETCH_WORKERS) as ex:
        list(ex.map(count_video_files, todo))


def count_video_files(root_dir):
    """Video-file count under root_dir (VIDEO_EXTENSIONS only), for the pool
    page's 'N episodes' line - count_files() above counts everything
    (nfo, posters, subs), which overstates episode count for a show whose
    folder has the usual Sonarr/Plex sidecar files."""
    now = time.monotonic()
    hit = _video_count_cache.get(root_dir)
    if hit and now - hit[0] < VIDEO_COUNT_TTL_SECONDS:
        return hit[1]
    if not os.path.isdir(root_dir):
        return 0
    total = 0
    for _dirpath, _dirs, filenames in os.walk(root_dir):
        for fname in filenames:
            if os.path.splitext(fname)[1].lower() in VIDEO_EXTENSIONS:
                total += 1
    if len(_video_count_cache) > 5000:
        _video_count_cache.clear()
    _video_count_cache[root_dir] = (now, total)
    return total


def run_migrations(conn):
    """Sequential, idempotent schema migrations keyed off a stored version.

    Replaces the old approach of inspecting PRAGMA table_info and guessing.
    That was fine for adding columns; it can't express a data migration like
    the one below."""
    current = int(get_setting_conn(conn, 'schema_version', '0') or 0)
    if current >= SCHEMA_VERSION:
        return

    if current < 2:
        _migrate_v2_seed_dripped_episodes(conn)

    if current < 3:
        _migrate_v3_unique_show_name(conn)

    if current < 4:
        _migrate_v4_job_runs_table(conn)

    if current < 5:
        _migrate_v5_drip_moves_table(conn)

    if current < 6:
        _migrate_v6_tvdb_columns(conn)

    if current < 7:
        _migrate_v7_excluded_episodes_table(conn)

    if current < 8:
        _migrate_v8_show_queue_table(conn)

    if current < 9:
        _migrate_v9_tags_column(conn)

    if current < 10:
        _migrate_v10_genre_recommendation_cache(conn)

    if current < 11:
        _migrate_v11_recommendation_posters(conn)

    if current < 12:
        _migrate_v12_clear_poster_cache(conn)

    if current < 13:
        _migrate_v13_retry_pool_tvdb_matches(conn)

    if current < 14:
        _migrate_v14_tvdb_series_cache(conn)

    if current < 15:
        _migrate_v15_target_end_date(conn)

    if current < 16:
        _migrate_v16_pool_dir(conn)

    if current < 17:
        _migrate_v17_suggestion_feedback(conn)

    if current < 18:
        _migrate_v18_tvdb_profile_cache(conn)

    if current < 19:
        _migrate_v19_watch_state(conn)

    if current < 20:
        _migrate_v20_queue_auto(conn)

    if current < 21:
        _migrate_v21_backups_on(conn)


    if current < 22:
        _migrate_v22_pool_marks(conn)

    if current < 23:
        _migrate_v23_up_next(conn)

    if current < 24:
        _migrate_v24_rematch_pool_tvdb(conn)

    conn.execute(
        f"INSERT INTO {SETTINGS_TABLE} (key, value) VALUES ('schema_version', ?) "
        f"ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),)
    )
    conn.commit()
    log.info("Schema migrated to version %d.", SCHEMA_VERSION)


def _migrate_v2_seed_dripped_episodes(conn):
    """Seeds dripped_episodes for shows that predate the table.

    Seeded by SCANNING plex_path - whatever is actually sitting in the Plex
    folder is what was actually dripped. The alternative was to trust the old
    (current_season, current_episode) pointer, but the entire reason for this
    migration is that the pointer could never be trusted: it can't represent
    gaps, and it silently excluded anything that arrived below it.

    Scanning self-corrects that drift. The trade-off is that an episode moved
    or deleted by hand becomes eligible to drip again, which is the safer
    direction to be wrong in - a re-drip is visible and harmless, a permanently
    skipped episode is neither."""
    rows = conn.execute(f"SELECT * FROM {TABLE_NAME}").fetchall()
    if not rows:
        return

    log.info("Migrating %d show(s) to episode-set tracking...", len(rows))
    for row in rows:
        show = dict(row)
        found = scan_episode_files(show['plex_path'])
        tags = sorted({(e['season'], e['episode']) for e in found})

        if not tags:
            log.info(
                "  '%s': nothing found in %s - starting with an empty dripped set.",
                show['show_name'], show['plex_path']
            )
            continue

        stamp = now_local().isoformat()
        conn.executemany(
            f"INSERT OR IGNORE INTO {DRIPPED_TABLE} (show_id, season, episode, dripped_at) "
            f"VALUES (?, ?, ?, ?)",
            [(show['id'], s, e, stamp) for s, e in tags]
        )

        old_pointer = (show.get('current_season'), show.get('current_episode'))
        highest = max(tags)
        note = "" if highest == old_pointer else f" (old pointer said S{old_pointer[0]:02d}E{old_pointer[1]:02d})"
        log.info(
            "  '%s': seeded %d episode(s) from disk, highest S%02dE%02d%s",
            show['show_name'], len(tags), highest[0], highest[1], note
        )
    conn.commit()


def _migrate_v3_unique_show_name(conn):
    """Enforces uniqueness on show_name at the database level.

    promote() already checked for an existing name before inserting, but
    save_edit() didn't, so a rename could still produce a duplicate. Two
    shows with the same name then collided in next_up_map on the dashboard,
    which is keyed by name. A unique index closes the gap regardless of
    which code path writes to the table - including any future one.

    Skipped, with a warning, if duplicates already exist - creating the index
    would simply fail, and silently doing nothing would hide that the data
    needs manual attention first."""
    dupes = conn.execute(f"""
        SELECT show_name, COUNT(*) c FROM {TABLE_NAME}
        GROUP BY show_name HAVING c > 1
    """).fetchall()
    if dupes:
        names = ", ".join(f"'{d['show_name']}' (x{d['c']})" for d in dupes)
        log.warning(
            "Skipping unique show_name migration - duplicates already exist: %s. "
            "Rename or remove one of each pair, then restart to apply the constraint.",
            names
        )
        return
    conn.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS idx_shows_name_unique ON {TABLE_NAME}(show_name);"
    )
    log.info("Added unique constraint on show_name.")


def _migrate_v4_job_runs_table(conn):
    """Adds a table recording each scheduled or manual drip run,
    so the dashboard can show 'last run: 6 shows dripped, 1 failed' instead
    of nothing at all. Previously a failed job was only visible in the
    container logs."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {JOB_RUNS_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            forced_show_id INTEGER,
            ran_count INTEGER NOT NULL DEFAULT 0,
            skipped_count INTEGER NOT NULL DEFAULT 0,
            error_count INTEGER NOT NULL DEFAULT 0,
            detail TEXT
        );
    """)
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_job_runs_started ON {JOB_RUNS_TABLE}(started_at DESC);"
    )
    log.info("Added job_runs table.")


def _migrate_v5_drip_moves_table(conn):
    """Undo support. The history table always stored a human-readable
    label ('dripped S01E01') but never the actual source/destination paths,
    so reverting a drip meant nothing to automate against. This records
    exactly what moved on each drip, keyed to the history row that
    describes it, so the paths can be walked backwards."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {DRIP_MOVES_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            history_id INTEGER NOT NULL,
            show_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            src_path TEXT NOT NULL,
            dest_path TEXT NOT NULL,
            undone INTEGER NOT NULL DEFAULT 0
        );
    """)
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_drip_moves_history ON {DRIP_MOVES_TABLE}(history_id);"
    )
    log.info("Added drip_moves table.")


def _migrate_v6_tvdb_columns(conn):
    """Adds tvdb_id so a show's TVDB match is remembered (not
    re-searched by name every time, which is unreliable for common titles
    and wastes API calls TVDB explicitly asks integrators to avoid)."""
    existing_cols = {r['name'] for r in conn.execute(f"PRAGMA table_info({TABLE_NAME})").fetchall()}
    if 'tvdb_id' not in existing_cols:
        conn.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN tvdb_id INTEGER;")
        log.info("Added tvdb_id column.")


def _migrate_v7_excluded_episodes_table(conn):
    """Per-episode exclude, Sonarr's 'unmonitor' equivalent - lets a specific
    episode be permanently skipped (a clip-show, a recap episode, whatever)
    without it counting against the show's remaining/progress numbers
    forever."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {EXCLUDED_TABLE} (
            show_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            excluded_at TEXT NOT NULL,
            PRIMARY KEY (show_id, season, episode)
        );
    """)
    log.info("Added excluded_episodes table.")


def _migrate_v8_show_queue_table(conn):
    """Show succession queue - a pool show can be queued to auto-promote
    either when another (currently active) show finishes its run, or on a
    specific date. Built for the common case of an 8-episode-season show
    needing a replacement lined up for its release-day slot without manual
    re-promoting every few weeks."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {QUEUE_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            show_name TEXT NOT NULL,
            trigger_type TEXT NOT NULL,
            trigger_show_id INTEGER,
            trigger_date TEXT,
            release_days TEXT NOT NULL,
            episodes_per_drop INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            triggered_at TEXT
        );
    """)
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_queue_pending ON {QUEUE_TABLE}(triggered_at);"
    )
    log.info("Added show_queue table.")


def _migrate_v15_target_end_date(conn):
    """Optional 'finish by' date per show, plus which dial the planner may
    turn to keep that date ('per_drop', 'days' or 'balanced'). Both NULL for
    a show with no target, which then behaves exactly as before."""
    existing_cols = {r['name'] for r in conn.execute(f"PRAGMA table_info({TABLE_NAME})").fetchall()}
    if 'target_end_date' not in existing_cols:
        conn.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN target_end_date TEXT;")
        log.info("Added target_end_date column.")
    if 'plan_mode' not in existing_cols:
        conn.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN plan_mode TEXT;")
        log.info("Added plan_mode column.")


def _migrate_v23_up_next(conn):
    """One ranked Up Next list for all shows. show_queue still holds what has
    been picked to follow a particular show; up_next is the list picks come
    from. up_next_slots remembers a slot you emptied ('hold', so it is not
    refilled behind your back) or were already asked about ('asked')."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {UP_NEXT_TABLE} (
            name_key TEXT PRIMARY KEY,
            show_name TEXT NOT NULL,
            position INTEGER NOT NULL,
            episodes_per_drop INTEGER,
            added_at TEXT NOT NULL
        );
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {UP_NEXT_SLOTS_TABLE} (
            show_id INTEGER PRIMARY KEY,
            show_name TEXT NOT NULL,
            state TEXT NOT NULL
        );
    """)
    cols = {r['name'] for r in conn.execute(f"PRAGMA table_info({QUEUE_TABLE})").fetchall()}
    if 'note' not in cols:
        conn.execute(f"ALTER TABLE {QUEUE_TABLE} ADD COLUMN note TEXT;")
    # Picking is on by default now; existing per-show queues are moved to the
    # list the first time it is used (that needs the files, not just the db).
    for key, value in (('auto_queue_enabled', '1'), ('up_next_import_pending', '1')):
        conn.execute(f"INSERT INTO {SETTINGS_TABLE} (key, value) VALUES (?, ?) "
                     f"ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    log.info("Added the Up Next list.")


def _migrate_v22_pool_marks(conn):
    """Your own labels on pool folders: shortlist (suggestions favour it),
    rewatchable (can be suggested again even if you finished it recently) and
    animation (counts as animated, so it returns to the animation pool)."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {POOL_MARKS_TABLE} (
            name_key TEXT PRIMARY KEY,
            shortlist INTEGER NOT NULL DEFAULT 0,
            rewatchable INTEGER NOT NULL DEFAULT 0,
            animation INTEGER NOT NULL DEFAULT 0
        );
    """)
    log.info("Added pool_marks table.")


def _migrate_v21_backups_on(conn):
    """Nightly backups are now on by default. An install that has never taken
    an automatic backup (and so never chose either way) gets them switched on;
    anyone who has used them keeps their own setting."""
    row = lambda k: conn.execute(f"SELECT value FROM {SETTINGS_TABLE} WHERE key = ?", (k,)).fetchone()
    flag, last = row('auto_backup_enabled'), row('last_auto_backup')
    if flag is not None and flag['value'] == '0' and (last is None or not last['value']):
        conn.execute(f"UPDATE {SETTINGS_TABLE} SET value = '1' WHERE key = 'auto_backup_enabled'")
        log.info("Turned on automatic nightly backups.")


def _migrate_v20_queue_auto(conn):
    """Marks queue entries that Unbinge added by itself (auto-queue), so they
    are labelled in the queue and easy to undo."""
    cols = {r['name'] for r in conn.execute(f"PRAGMA table_info({QUEUE_TABLE})").fetchall()}
    if 'auto' not in cols:
        conn.execute(f"ALTER TABLE {QUEUE_TABLE} ADD COLUMN auto INTEGER NOT NULL DEFAULT 0;")
        log.info("Added auto column to the queue.")


def _migrate_v19_watch_state(conn):
    """When each episode was watched in Plex (by the account behind
    PLEX_TOKEN), copied here by the hourly watch sync so the dashboard can
    show how far behind you are and how long you take to watch a drip."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {WATCH_STATE_TABLE} (
            show_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            watched_at TEXT NOT NULL,
            PRIMARY KEY (show_id, season, episode)
        );
    """)
    log.info("Added watch_state table.")


def _migrate_v18_tvdb_profile_cache(conn):
    """Airing status, first year, runtime and network per TVDB series, for
    ranking suggestions (finished series first, similar era and length)."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {TVDB_PROFILE_CACHE_TABLE} (
            tvdb_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL DEFAULT '',
            year INTEGER,
            runtime INTEGER,
            network TEXT DEFAULT '',
            cached_at TEXT NOT NULL
        );
    """)
    log.info("Added tvdb_profile_cache table.")


def _migrate_v17_suggestion_feedback(conn):
    """Memory for the 'up next' suggestions: a show you said 'not interested'
    in is hidden until dismissed_until, and shown_weeks counts how many
    different weeks a pool show has been suggested, so one that keeps being
    ignored gradually gives way to fresher picks."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {SUGGESTION_FEEDBACK_TABLE} (
            name_key TEXT PRIMARY KEY,
            show_name TEXT NOT NULL,
            dismissed_until TEXT,
            shown_weeks INTEGER NOT NULL DEFAULT 0,
            last_shown_week TEXT
        );
    """)
    log.info("Added suggestion_feedback table.")


def _migrate_v16_pool_dir(conn):
    """Which pool folder a show was promoted from, so it goes back to the same
    one (TV100 vs the animation folder). NULL on shows added earlier, which
    fall back to the genre rule in return_pool_dir()."""
    existing_cols = {r['name'] for r in conn.execute(f"PRAGMA table_info({TABLE_NAME})").fetchall()}
    if 'pool_dir' not in existing_cols:
        conn.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN pool_dir TEXT;")
        log.info("Added pool_dir column.")


def _migrate_v9_tags_column(conn):
    """Freeform tags per show, for organizing/filtering a larger library -
    'anime', 'kids', whatever grouping is useful. Stored as a simple
    comma-separated string rather than a separate table; tags here don't
    need their own identity (no rename-cascade, no shared metadata), so a
    join table would be unjustified complexity for what's just a filter
    label."""
    existing_cols = {r['name'] for r in conn.execute(f"PRAGMA table_info({TABLE_NAME})").fetchall()}
    if 'tags' not in existing_cols:
        conn.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN tags TEXT DEFAULT '';")
        log.info("Added tags column.")


def _migrate_v10_genre_recommendation_cache(conn):
    """"What should I queue next?" recommendations, matched by TVDB genre
    against the show that's finishing. Two small caches rather than one:

    - pool_tvdb_cache resolves a POOL FOLDER NAME (a show sitting on disk,
      never promoted, with no row of its own anywhere) to the TVDB id TVDB's
      search matched it to - this is the expensive, fuzzy part (one TVDB
      search call per folder name), so it's only ever done once per folder.
    - tvdb_genre_cache resolves a TVDB ID to its genre list. Kept separate
      from the above because a show's genres are looked up the same way
      whether the id came from a pool-folder search OR from a show that's
      already TVDB-linked (which has its tvdb_id already, no search
      needed) - one cache serves both instead of duplicating genre data
      under two different keys for the same series.

    Both cache "no match found" the same as a real result (tvdb_id NULL,
    or genres '') rather than leaving the row out entirely - otherwise a
    show TVDB genuinely doesn't recognize would get re-searched on every
    single recommendation request forever."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {POOL_TVDB_CACHE_TABLE} (
            folder_name TEXT PRIMARY KEY,
            tvdb_id INTEGER,
            cached_at TEXT NOT NULL
        );
    """)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {TVDB_GENRE_CACHE_TABLE} (
            tvdb_id INTEGER PRIMARY KEY,
            genres TEXT NOT NULL DEFAULT '',
            poster_url TEXT DEFAULT '',
            cached_at TEXT NOT NULL
        );
    """)
    log.info("Added pool_tvdb_cache and tvdb_genre_cache tables.")


def _migrate_v11_recommendation_posters(conn):
    """Adds poster_url to tvdb_genre_cache for anyone who already ran the v10
    migration before this column existed - v10's CREATE TABLE IF NOT EXISTS
    is a no-op on an install that already has the table, so a plain ALTER is
    needed to backfill the column there. New installs get it straight from
    v10's CREATE TABLE above and just skip this.

    Rows written before this column existed keep their original cached_at,
    which get_genre_data_for_tvdb_id treats as "fresh" for 30 days - so
    without clearing them out here, every show genre-matched before this
    update would show a blank poster for a month before ever being
    refetched with poster support. It's only a cache, so wiping it is free:
    the next recommendations request just repopulates it, same as a cold
    cache always has."""
    existing_cols = {r['name'] for r in conn.execute(f"PRAGMA table_info({TVDB_GENRE_CACHE_TABLE})").fetchall()}
    if 'poster_url' not in existing_cols:
        conn.execute(f"ALTER TABLE {TVDB_GENRE_CACHE_TABLE} ADD COLUMN poster_url TEXT DEFAULT '';")
        conn.execute(f"DELETE FROM {TVDB_GENRE_CACHE_TABLE};")
        log.info("Added poster_url column to tvdb_genre_cache and cleared existing (poster-less) cache rows.")


def _migrate_v12_clear_poster_cache(conn):
    """Catches installs that already ran v11 while it still had the bug: the
    ALTER there added poster_url but left cached_at untouched on existing
    rows, so get_genre_data_for_tvdb_id kept treating them as fresh and
    never went back to TVDB to actually fill in a poster - for up to 30
    days, until that cache naturally expired. Unconditional and idempotent:
    on an install that already got a clean v11 (or is brand new), this just
    clears an already-empty or already-correct table, which costs
    nothing."""
    conn.execute(f"DELETE FROM {TVDB_GENRE_CACHE_TABLE};")
    log.info("Cleared tvdb_genre_cache so posters get refetched.")


def _migrate_v24_rematch_pool_tvdb(conn):
    """Pool folders used to take TVDB's first search result unchecked. They are
    matched properly now (title and year scored, .plexmatch trusted), so the
    old guesses are cleared and re-resolved on next use. Just a cache."""
    conn.execute(f"DELETE FROM {POOL_TVDB_CACHE_TABLE};")
    log.info("Cleared pool_tvdb_cache so pool folders get re-matched with the scored matcher.")


def _migrate_v13_retry_pool_tvdb_matches(conn):
    """resolve_pool_folder_tvdb_id now searches TVDB with release-name junk
    (1080p, x264, S01, etc.) stripped out instead of the raw folder name,
    which should let a lot more of a real download library actually match
    something on TVDB. Anything already cached in pool_tvdb_cache - match
    or "no match" alike - was resolved with the OLD, unstripped search, so
    it's cleared here to get a fair second attempt with the better query.
    Just a cache; the next recommendations request repopulates it."""
    conn.execute(f"DELETE FROM {POOL_TVDB_CACHE_TABLE};")
    log.info("Cleared pool_tvdb_cache so pool folders get re-matched with cleaned-up search terms.")


def _migrate_v14_tvdb_series_cache(conn):
    """tvdb_get_series_details (poster + per-season episode counts, used to
    detect genuinely-missing episodes on the show detail page) was making
    two live TVDB requests on every single show-detail page view for a
    linked show, with no caching at all - unlike the genre lookups, which
    already had a cache table. A season's episode count barely ever
    changes mid-run, so a short (12-hour) cache removes that from the
    request path almost entirely while still picking up a new season
    within half a day of it appearing on TVDB."""
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {TVDB_SERIES_CACHE_TABLE} (
            tvdb_id INTEGER PRIMARY KEY,
            poster_url TEXT DEFAULT '',
            name TEXT DEFAULT '',
            season_episode_counts TEXT NOT NULL DEFAULT '{{}}',
            cached_at TEXT NOT NULL
        );
    """)
    log.info("Added tvdb_series_cache table.")


def get_setting_conn(conn, key, default=''):
    """get_setting against an existing connection, for use inside migrations
    that are already holding one."""
    try:
        row = conn.execute(f"SELECT value FROM {SETTINGS_TABLE} WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return default
    if row is None or row['value'] is None:
        return default
    return row['value']


def get_dripped_set(conn, show_id):
    """The set of (season, episode) tuples already dripped for this show."""
    rows = conn.execute(
        f"SELECT season, episode FROM {DRIPPED_TABLE} WHERE show_id = ?", (show_id,)
    ).fetchall()
    return {(r['season'], r['episode']) for r in rows}


def mark_dripped(conn, show_id, tags):
    stamp = now_local().isoformat()
    conn.executemany(
        f"INSERT OR IGNORE INTO {DRIPPED_TABLE} (show_id, season, episode, dripped_at) "
        f"VALUES (?, ?, ?, ?)",
        [(show_id, s, e, stamp) for s, e in tags]
    )


def clear_dripped(conn, show_id):
    conn.execute(f"DELETE FROM {DRIPPED_TABLE} WHERE show_id = ?", (show_id,))
    conn.execute(f"DELETE FROM {EXCLUDED_TABLE} WHERE show_id = ?", (show_id,))


def is_special(season):
    return season == SPECIALS_SEASON


def get_excluded_set(conn, show_id):
    """The set of (season, episode) tuples permanently excluded for this
    show - Sonarr's 'unmonitor' equivalent. An excluded episode is treated
    exactly like a special: never chosen for a batch, never counted as
    remaining, so a clip-show or recap episode you don't want delivered
    can't block the season's progress count forever."""
    rows = conn.execute(
        f"SELECT season, episode FROM {EXCLUDED_TABLE} WHERE show_id = ?", (show_id,)
    ).fetchall()
    return {(r['season'], r['episode']) for r in rows}


def exclude_episode(conn, show_id, season, episode):
    conn.execute(
        f"INSERT OR IGNORE INTO {EXCLUDED_TABLE} (show_id, season, episode, excluded_at) VALUES (?, ?, ?, ?)",
        (show_id, season, episode, now_local().isoformat())
    )


def unexclude_episode(conn, show_id, season, episode):
    conn.execute(
        f"DELETE FROM {EXCLUDED_TABLE} WHERE show_id = ? AND season = ? AND episode = ?",
        (show_id, season, episode)
    )


def remaining_episode_files(vault_path, dripped, excluded=frozenset()):
    """Files in the vault still waiting to drip.

    Replaces the old `(season, episode) > (current_season, current_episode)`
    comparison. Membership in a set has no ordering, so an episode arriving
    below whatever dripped most recently is treated exactly like any other
    undripped episode.

    Specials and manually-excluded episodes are filtered out here, which
    covers every caller at once: neither is ever chosen for a batch, and
    neither ever counts as "something remaining", so either kind can't hold
    a finished show open forever."""
    return [
        e for e in scan_episode_files(vault_path)
        if not is_special(e['season'])
        and (e['season'], e['episode']) not in dripped
        and (e['season'], e['episode']) not in excluded
    ]


def distinct_episode_tags(episode_files):
    """Ordered, de-duplicated (season, episode) tags. An episode may be several
    files - video plus subtitles - which must move together and count once."""
    seen = []
    for e in episode_files:
        key = (e['season'], e['episode'])
        if key not in seen:
            seen.append(key)
    return seen


def group_by_file(entries):
    """Recombines scan_episode_files' one-entry-per-tag output back into one
    unit per physical file.

    A double-episode file like S01E01E02.mkv produces two entries sharing the
    same abs_path. Grouping them is what lets batch selection treat "deliver
    episode 1" and "deliver episode 2" as the single move they actually are -
    you cannot move half a combined file, so choosing either of its tags has
    to pull in both."""
    by_path = {}
    order = []
    for e in entries:
        key = e['abs_path']
        if key not in by_path:
            by_path[key] = {'abs_path': e['abs_path'], 'rel_path': e['rel_path'], 'tags': []}
            order.append(key)
        by_path[key]['tags'].append((e['season'], e['episode']))

    units = []
    for key in order:
        unit = by_path[key]
        unit['tags'] = sorted(set(unit['tags']))
        units.append(unit)
    units.sort(key=lambda u: (u['tags'][0], u['rel_path']))
    return units


def compute_next_batch(vault_path, dripped, episodes_per_drop, excluded=frozenset()):
    """The single source of truth for 'what drips next'.

    process_show_drip and preview_show_drip both call this. They used to
    duplicate the logic, which meant the Preview button could drift out of
    step with the real run and quietly start lying.

    Returns (target_eps, batch): target_eps is every (season, episode) tag
    committed this round, batch is the list of physical-file units to move.
    For an ordinary show, episodes_per_drop=N means exactly N units each
    contributing one new tag - identical to the old behaviour. A combined
    episode file can overshoot the requested count by one file's worth of
    extra episodes, which is unavoidable: delivering S01E01 from an
    S01E01E02.mkv delivers E02 in the same breath, whether asked for or not."""
    remaining = remaining_episode_files(vault_path, dripped, excluded)
    if not remaining:
        return [], []

    units = group_by_file(remaining)
    target = max(1, episodes_per_drop)

    # Phase 1 - decide which TAGS are committed this round. Walking units in
    # order and pulling in a whole combo file's tags at once is what makes
    # choosing S01E01 from an S01E01E02.mkv also commit E02, even though
    # that's one file contributing two tags instead of the usual one.
    committed_tags = set()
    for unit in units:
        if len(committed_tags) >= target:
            break
        new_tags = [t for t in unit['tags'] if t not in committed_tags]
        if not new_tags:
            continue
        committed_tags.update(unit['tags'])

    # Phase 2 - batch is every unit that delivers ANY committed tag, not just
    # the first one that introduced it. This is what pulls a subtitle file
    # along with its video: they're separate files (separate units) sharing
    # one tag, and the video alone reaching phase 1 first must not leave the
    # subtitle behind. Doing this as one pass (deciding AND collecting
    # together) was the bug - it skipped exactly this case.
    batch = [u for u in units if set(u['tags']) & committed_tags]

    return sorted(committed_tags), batch


CONFLICTS_DIRNAME = '_unbinge_conflicts'


def files_look_identical(path_a, path_b):
    """Cheap duplicate check: same size and same mtime to the second.

    Deliberately not a hash - these are multi-gigabyte video files on a
    network-backed mount, and hashing them would take minutes per graduation.
    Size plus mtime is what every sync tool uses for the same reason, and the
    consequence of a false negative here is a file parked in _unbinge_conflicts
    rather than anything being lost."""
    try:
        sa, sb = os.stat(path_a), os.stat(path_b)
    except OSError:
        return False
    return sa.st_size == sb.st_size and int(sa.st_mtime) == int(sb.st_mtime)


def merge_directory(src_dir, dest_dir):
    """Moves every file from src_dir into dest_dir, merging rather than
    overwriting, preserving subfolder structure, then removes the emptied-out
    src_dir.

    Returns {'moved': int, 'duplicates': int, 'conflicts': [rel_path],
             'failures': [(rel_path, error)]}.

    Two behaviours worth knowing about:

    Collisions are no longer deleted. The previous version called
    os.remove() on the source whenever the destination name already existed,
    with no comparison and no log line. That's correct for the artwork case it
    was written for (copied, not moved, so genuinely duplicated) but it also
    silently destroyed any genuinely different file with a matching name. Now
    identical files are dropped as before, and differing ones are parked in a
    _unbinge_conflicts folder with a loud warning.

    Every file operation is wrapped. On a Windows/NTFS bind mount Plex
    takes mandatory locks while scanning or streaming, so a move can fail in
    ways it never would on Linux. Previously one locked file aborted the whole
    merge partway, leaving a show split across two directories with no record
    of how far it got. Now failures are collected and the rest of the merge
    continues, and src_dir is left in place so nothing is stranded."""
    report = {'moved': 0, 'duplicates': 0, 'conflicts': [], 'failures': []}
    if not os.path.isdir(src_dir):
        return report

    os.makedirs(dest_dir, exist_ok=True)
    for dirpath, _dirs, filenames in os.walk(src_dir):
        for fname in filenames:
            abs_src = os.path.join(dirpath, fname)
            rel_path = os.path.relpath(abs_src, src_dir)
            dest_path = os.path.join(dest_dir, rel_path)

            try:
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)

                if os.path.exists(dest_path):
                    if files_look_identical(abs_src, dest_path):
                        # A true duplicate - the artwork case this branch was
                        # originally written for. Safe to drop.
                        os.remove(abs_src)
                        report['duplicates'] += 1
                        continue

                    # Different content, same name. Never destroy it.
                    conflict_path = os.path.join(dest_dir, CONFLICTS_DIRNAME, rel_path)
                    os.makedirs(os.path.dirname(conflict_path), exist_ok=True)
                    shutil.move(abs_src, conflict_path)
                    report['conflicts'].append(rel_path)
                    log.warning(
                        "Filename collision on '%s': destination copy kept, source "
                        "moved to %s (sizes differ, so this is not a duplicate).",
                        rel_path, os.path.join(CONFLICTS_DIRNAME, rel_path)
                    )
                    continue

                shutil.move(abs_src, dest_path)
                report['moved'] += 1

            except OSError as e:
                # Almost always a Windows file lock held by Plex.
                report['failures'].append((rel_path, str(e)))
                log.error("Could not move '%s' out of %s: %s", rel_path, src_dir, e)

    if report['failures']:
        log.error(
            "%d file(s) could not be moved out of %s - leaving the folder in "
            "place rather than half-emptying it. This is usually Plex holding "
            "a file open; retry once it has finished scanning.",
            len(report['failures']), src_dir
        )
        return report

    remove_empty_dirs(src_dir)
    try:
        os.rmdir(src_dir)
    except OSError:
        pass
    return report


def trigger_plex_refresh():
    """Best-effort Plex library scan. Never lets a Plex failure interrupt
    the file-moving logic that already succeeded."""
    if not PLEX_URL or not PLEX_TOKEN:
        return
    try:
        from plexapi.server import PlexServer
        plex = PlexServer(PLEX_URL, PLEX_TOKEN)
        if PLEX_LIBRARY_ID:
            section = plex.library.sectionByID(int(PLEX_LIBRARY_ID))
            section.update()
        else:
            plex.library.update()
        log.info("Triggered Plex library refresh.")
    except Exception as e:
        log.warning("Plex refresh failed (non-fatal): %s", e)


# ---------------------------------------------------------------------------
# Plex watch progress
#
# Reads which dripped episodes have been watched in Plex (only the account
# behind PLEX_TOKEN counts) so Unbinge can show the day an episode dripped
# next to the day it was watched, how long that usually takes, and when a
# show is falling behind. Read-only: it never changes anything in Plex.
# ---------------------------------------------------------------------------
def _date_of(iso):
    try:
        return datetime.fromisoformat(iso).date()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Drip logic
# ---------------------------------------------------------------------------
def ics_escape(text):
    """Escapes text per RFC 5545 section 3.3.11 - backslash, semicolon,
    comma, and newline all need escaping inside an iCalendar text value.
    Order matters: backslash must be escaped first, or escaping the other
    characters would double-escape the backslashes just added."""
    text = str(text or '')
    text = text.replace('\\', '\\\\')
    text = text.replace(';', '\\;')
    text = text.replace(',', '\\,')
    text = text.replace('\n', '\\n')
    return text


def ics_uid_slug(text):
    """Reduces text to a UID-safe token: alphanumerics only, everything
    else collapsed to a hyphen. UIDs just need to be opaque and unique, not
    human-readable, and keeping them free of spaces/punctuation avoids
    relying on any calendar client's tolerance for unusual characters in
    what's meant to be a simple identifier."""
    return re.sub(r'[^A-Za-z0-9]+', '-', str(text or '')).strip('-').lower() or 'show'


def ics_fold_line(line):
    """RFC 5545 requires lines longer than 75 OCTETS to be 'folded' with a
    CRLF followed by a single leading space. The limit is bytes, not
    characters - a naive char-count slice undercounts anything containing a
    multi-byte UTF-8 character (the 📺/📡 emoji used in event titles are 4
    bytes each), which let lines slip through at or just under 75 characters
    while actually exceeding 75 bytes. Folds on a real byte boundary,
    backing off if a slice would land inside a multi-byte sequence rather
    than corrupting the character."""
    encoded = line.encode('utf-8')
    if len(encoded) <= 75:
        return line

    def safe_slice(data, limit):
        """The largest prefix of `data` that's <=limit bytes and decodes
        cleanly - i.e. doesn't end mid-character."""
        cut = min(limit, len(data))
        while cut > 0:
            try:
                data[:cut].decode('utf-8')
                return cut
            except UnicodeDecodeError:
                cut -= 1
        return 0

    parts = []
    first_cut = safe_slice(encoded, 75)
    parts.append(encoded[:first_cut].decode('utf-8'))
    rest = encoded[first_cut:]
    while rest:
        cut = safe_slice(rest, 74)  # 74, leaving room for the leading space
        parts.append(' ' + rest[:cut].decode('utf-8'))
        rest = rest[cut:]
    return '\r\n'.join(parts)


def build_ical_feed():
    """Builds the combined .ics calendar: Unbinge's own projected
    drip/cooldown/graduate schedule, plus - if Sonarr is configured - real
    upcoming air dates across the whole Sonarr library. Two clearly
    different event types in one feed, since Google Calendar subscribes to
    one URL and the two are more useful seen together than as separate
    subscriptions to manage.

    Drip-type events get a real time (the configured drip hour/minute) since
    that's an actual scheduled moment; Sonarr air-date events use whatever
    time Sonarr reports, falling back to an all-day event if only a bare
    date is available."""
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//Unbinge//Schedule//EN',
        'CALSCALE:GREGORIAN',
        'METHOD:PUBLISH',
        'X-WR-CALNAME:Unbinge Schedule',
        'REFRESH-INTERVAL;VALUE=DURATION:PT12H',
    ]

    now_stamp = datetime.now(dt_timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    drip_hour = int(get_setting('drip_hour', '3') or 3)
    drip_minute = int(get_setting('drip_minute', '0') or 0)

    action_labels = {'drip': 'Drip', 'cooldown': 'Cooldown', 'graduate': 'Back in library'}
    for i, ev in enumerate(project_schedule(weeks_ahead=8)):
        start_dt = datetime.combine(ev['date'], datetime.min.time(), tzinfo=LOCAL_TZ)
        start_dt = start_dt.replace(hour=drip_hour, minute=drip_minute)
        end_dt = start_dt + timedelta(minutes=30)
        label = action_labels.get(ev['action'], ev['action'].title())

        lines += [
            'BEGIN:VEVENT',
            f'UID:unbinge-{i}-{ev["date"].isoformat()}-{ics_uid_slug(ev["show_name"])}@unbinge',
            f'DTSTAMP:{now_stamp}',
            f'DTSTART;TZID={LOCAL_TZ}:{start_dt.strftime("%Y%m%dT%H%M%S")}',
            f'DTEND;TZID={LOCAL_TZ}:{end_dt.strftime("%Y%m%dT%H%M%S")}',
            f'SUMMARY:📺 {ics_escape(ev["show_name"])} - {label}',
            f'DESCRIPTION:{ics_escape(ev["detail"])}',
            'END:VEVENT',
        ]

    sonarr_events, sonarr_err = sonarr_get_calendar(days_ahead=56)
    if not sonarr_err:
        for i, ev in enumerate(sonarr_events):
            ep_label = f"S{ev['season']:02d}E{ev['episode']:02d}"
            if ev['episode_title']:
                ep_label += f" - {ics_escape(ev['episode_title'])}"
            status = 'already downloaded' if ev['has_file'] else 'not yet downloaded'
            lines += [
                'BEGIN:VEVENT',
                f'UID:unbinge-sonarr-{i}-{ev["air_date"].isoformat()}-{ics_uid_slug(ev["show_name"])}@unbinge',
                f'DTSTAMP:{now_stamp}',
                f'DTSTART;VALUE=DATE:{ev["air_date"].strftime("%Y%m%d")}',
                f'SUMMARY:📡 {ics_escape(ev["show_name"])} {ep_label} airs',
                f'DESCRIPTION:{ics_escape(f"Via Sonarr - {status}")}',
                'END:VEVENT',
            ]

    lines.append('END:VCALENDAR')
    return '\r\n'.join(ics_fold_line(l) for l in lines) + '\r\n'


def project_schedule(weeks_ahead=6, shows=None):
    """Builds a forward-looking agenda of expected drip/cooldown/graduation
    events for every active, non-paused show, based on its actual remaining
    vault episodes and configured release days. This is a projection, not a
    guarantee - if a show is paused, edited, or files change on disk, the
    real outcome may differ from what's shown here.

    `shows`: pass an already-loaded list from load_shows() when the caller
    has one (e.g. the dashboard, which needs both the raw show list and the
    schedule projection for the same request) to skip a second full
    load_shows() pass - that's a DB query plus a vault directory walk per
    show, so reusing one list instead of loading twice roughly halves the
    dashboard's per-request cost. Defaults to a fresh load_shows() so every
    other existing caller (Discord embed, /schedule page) is unaffected."""
    events = []
    today = today_local()
    horizon = today + timedelta(days=weeks_ahead * 7)

    for show in (shows if shows is not None else load_shows()):
        if show['paused']:
            continue
        days = parse_release_days(show['release_days'])
        if not days:
            continue

        if show['completed_at']:
            ready = cooldown_graduation_date(show['completed_at']) or today
            d = next_occurrence(max(today, ready), days)
            if d and d <= horizon:
                events.append({'date': d, 'show_name': show['show_name'], 'action': 'graduate',
                                'detail': 'Returns to the main library', 'poster_url': show['poster_url']})
            continue

        # Reuse the dripped/excluded sets load_shows() already computed for
        # this show rather than re-querying them, when they're available
        # (load_shows() always attaches them; a plain dict passed in from
        # elsewhere falls back to a fresh lookup).
        if '_dripped_set' in show and '_excluded_set' in show:
            dripped = show['_dripped_set']
            excluded = show['_excluded_set']
        else:
            with closing(get_db()) as conn:
                dripped = get_dripped_set(conn, show['id'])
                excluded = get_excluded_set(conn, show['id'])
        remaining_files = show.get('_remaining_files')
        if remaining_files is None:
            remaining_files = remaining_episode_files(show['vault_path'], dripped, excluded)
        seen_eps = distinct_episode_tags(remaining_files)

        cursor_date = today
        idx = 0
        per_drop = max(1, show['episodes_per_drop'])
        while idx < len(seen_eps):
            cursor_date = next_occurrence(cursor_date, days, inclusive=(idx == 0))
            if not cursor_date or cursor_date > horizon:
                break
            batch = seen_eps[idx:idx + per_drop]
            idx += len(batch)
            label = ", ".join(f"S{s:02d}E{e:02d}" for s, e in batch)
            is_final = idx >= len(seen_eps)
            events.append({'date': cursor_date, 'show_name': show['show_name'], 'action': 'drip',
                            'detail': label + (" · final episode" if is_final else ""),
                            'poster_url': show['poster_url']})
            cursor_date = cursor_date + timedelta(days=1)

        if idx >= len(seen_eps) and cursor_date <= horizon:
            cooldown_date = next_occurrence(cursor_date, days)
            if cooldown_date and cooldown_date <= horizon:
                events.append({'date': cooldown_date, 'show_name': show['show_name'], 'action': 'cooldown',
                                'detail': 'No episodes left - cooldown begins', 'poster_url': show['poster_url']})
                graduate_date = next_occurrence(
                    cooldown_date + timedelta(days=max(1, get_cooldown_grace_days())), days)
                if graduate_date and graduate_date <= horizon:
                    events.append({'date': graduate_date, 'show_name': show['show_name'], 'action': 'graduate',
                                    'detail': 'Returns to the main library', 'poster_url': show['poster_url']})

    events.sort(key=lambda e: (e['date'], e['show_name']))
    return events


def preview_show_drip(show, conn=None):
    """Dry-run: reports what process_show_drip WOULD do, without touching
    the filesystem or the database. Used by the Preview button."""
    show_name = show['show_name']

    if conn is not None:
        dripped = get_dripped_set(conn, show['id'])
        excluded = get_excluded_set(conn, show['id'])
    else:
        with closing(get_db()) as own_conn:
            dripped = get_dripped_set(own_conn, show['id'])
            excluded = get_excluded_set(own_conn, show['id'])

    if show['completed_at']:
        recheck_remaining = remaining_episode_files(show['vault_path'], dripped, excluded)
        if recheck_remaining:
            return {'action': 'resume', 'detail': f"Cooldown would be cancelled - {len(recheck_remaining)} file(s) found waiting in the vault"}
        ready = cooldown_graduation_date(show['completed_at'])
        if ready and ready > today_local():
            ended, source = series_known_ended(show)
            if ended:
                return {'action': 'graduate', 'detail': f"{source} says the series has ended - would return to {return_pool_dir(show)} without waiting"}
            return {'action': 'cooldown', 'detail': f"Still cooling down until {ready.isoformat()} - would not graduate yet"}
        return {'action': 'graduate', 'detail': f"Would move the completed folder back to {return_pool_dir(show)}"}

    target_eps, batch = compute_next_batch(
        show['vault_path'], dripped, show['episodes_per_drop'], excluded
    )
    if not target_eps:
        return {'action': 'cooldown', 'detail': "No episodes left in the vault - cooldown would start"}

    label = ", ".join(f"S{s:02d}E{e:02d}" for s, e in target_eps)
    filenames = [os.path.basename(u['rel_path']) for u in batch]
    return {
        'action': 'drip',
        'detail': f"Would drip {label} ({len(batch)} file(s))",
        'files': filenames,
    }


def get_undoable_drip():
    """The most recent 'dripped' history entry that hasn't already been
    undone (and hasn't been superseded by a later drip of the same show,
    since undoing an old drip while a newer one has already built on top of
    it would be confusing at best). Returns None if there's nothing to
    undo."""
    with closing(get_db()) as conn:
        row = conn.execute(f"""
            SELECT h.id, h.show_id, h.show_name, h.detail, h.occurred_at
            FROM {HISTORY_TABLE} h
            WHERE h.action = 'dripped'
              AND EXISTS (SELECT 1 FROM {DRIP_MOVES_TABLE} m WHERE m.history_id = h.id AND m.undone = 0)
            ORDER BY h.occurred_at DESC
            LIMIT 1
        """).fetchone()
    return dict(row) if row else None


UNDO_WINDOW_DAYS = 7


def get_undoable_drips(days=UNDO_WINDOW_DAYS):
    """Every drip from the last `days` days that can still be put back:
    [{'id', 'show_id', 'show_name', 'detail', 'occurred_at'}], newest first.
    Only shows that are still active qualify (see undo_drip)."""
    since = (now_local() - timedelta(days=days)).isoformat()
    with closing(get_db()) as conn:
        rows = conn.execute(f"""
            SELECT h.id, h.show_id, h.show_name, h.detail, h.occurred_at
            FROM {HISTORY_TABLE} h
            WHERE h.action = 'dripped' AND h.occurred_at >= ?
              AND EXISTS (SELECT 1 FROM {DRIP_MOVES_TABLE} m WHERE m.history_id = h.id AND m.undone = 0)
              AND EXISTS (SELECT 1 FROM {TABLE_NAME} t WHERE t.id = h.show_id)
            ORDER BY h.occurred_at DESC
        """, (since,)).fetchall()
    return [dict(r) for r in rows]


def undo_drip(history_id):
    """Reverses one drip: moves every file it moved back from plex_path to
    its original vault_path location, and un-marks those episodes as
    dripped so the next scheduled run picks them up again.

    Returns (success: bool, message: str). Refuses (rather than partially
    undoing) if the show has since graduated or been deleted - at that point
    the vault_path this move recorded may no longer be meaningful, and
    silently recreating a folder for a show that no longer exists in the
    active list would be more confusing than declining."""
    with closing(get_db()) as conn:
        moves = conn.execute(
            f"SELECT * FROM {DRIP_MOVES_TABLE} WHERE history_id = ? AND undone = 0",
            (history_id,)
        ).fetchall()
        if not moves:
            return False, "Nothing to undo - this drip was already reverted or has no recorded moves."

        show_id = moves[0]['show_id']
        show_row = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
        if not show_row:
            return False, "Can't undo - that show is no longer active (deleted or graduated since)."
        show = dict(show_row)

        moved_back, failed = [], []
        for m in moves:
            try:
                os.makedirs(os.path.dirname(m['src_path']), exist_ok=True)
                if os.path.exists(m['dest_path']):
                    shutil.move(m['dest_path'], m['src_path'])
                    moved_back.append(m)
                else:
                    # Already gone from plex_path (manually deleted, moved,
                    # etc.) - nothing to move back, but still un-mark it as
                    # dripped so it's eligible again, since that's the more
                    # useful outcome than silently doing nothing.
                    moved_back.append(m)
            except OSError as e:
                failed.append((m, e))
                log.error("Undo failed for '%s': could not move %s back: %s", show['show_name'], m['dest_path'], e)

        if not moved_back:
            return False, f"Undo failed - all {len(failed)} file(s) could not be moved (likely locked)."

        for m in moved_back:
            conn.execute(f"UPDATE {DRIP_MOVES_TABLE} SET undone = 1 WHERE id = ?", (m['id'],))
            conn.execute(
                f"DELETE FROM {DRIPPED_TABLE} WHERE show_id = ? AND season = ? AND episode = ?",
                (m['show_id'], m['season'], m['episode'])
            )

        # If the show had already moved on to cooldown/graduation off the
        # back of this drip emptying the vault, undoing needs to reopen it.
        conn.execute(f"UPDATE {TABLE_NAME} SET completed_at = NULL WHERE id = ?", (show_id,))

        undone_tags = sorted({(m['season'], m['episode']) for m in moved_back})
        label = ", ".join(f"S{s:02d}E{e:02d}" for s, e in undone_tags)
        detail = f"Reverted {label} ({len(moved_back)} file(s))"
        if failed:
            detail += f" - {len(failed)} file(s) could not be moved and remain in Plex"
        log_history(conn, show_id, show['show_name'], 'undone', detail)
        conn.commit()

    remove_empty_dirs(os.path.dirname(moves[0]['dest_path']) if moves else '')
    trigger_plex_refresh()
    msg = f"Undid the last drip for '{show['show_name']}': {label}"
    if failed:
        msg += f" ({len(failed)} file(s) could not be reverted)"
    return True, msg


def check_and_advance_queue(trigger_show_id=None):
    """Checks the show_queue table for entries that should fire now, and
    promotes them via promote_show_internal.

    Two independent trigger types, matching what was asked for:
    - 'after_show': fires the moment trigger_show_id's row stops existing
      (graduated, deleted, or bulk-deleted) - called explicitly with that
      id right after the row is removed, from every place a show can leave
      the active list.
    - 'date': fires once trigger_date has arrived - checked once per
      scheduled run (not on every dashboard load), since it doesn't depend
      on any other show's lifecycle event.

    A queue entry whose target pool folder no longer exists is left in
    place with a logged warning rather than silently dropped - the user
    might just be mid-reorganizing their pool, and losing the queue entry
    entirely would be a worse failure mode than asking again next time."""
    fired = []
    with closing(get_db()) as conn:
        if trigger_show_id is not None:
            rows = conn.execute(
                f"SELECT * FROM {QUEUE_TABLE} WHERE trigger_type = 'after_show' "
                f"AND trigger_show_id = ? AND triggered_at IS NULL",
                (trigger_show_id,)
            ).fetchall()
        else:
            today_str = today_local().isoformat()
            rows = conn.execute(
                f"SELECT * FROM {QUEUE_TABLE} WHERE trigger_type = 'date' "
                f"AND trigger_date <= ? AND triggered_at IS NULL",
                (today_str,)
            ).fetchall()

        for row in rows:
            entry = dict(row)
            ok, message, new_show_id, _status_code = promote_show_internal(
                entry['show_name'], entry['release_days'], entry['episodes_per_drop']
            )
            if ok:
                conn.execute(
                    f"UPDATE {QUEUE_TABLE} SET triggered_at = ? WHERE id = ?",
                    (now_local().isoformat(), entry['id'])
                )
                conn.commit()
                log.info("Queue entry fired: '%s' promoted (%s).", entry['show_name'], message)
                fired.append((entry['show_name'], True, message))

                # An after_show successor is meant to pick up the vacated
                # slot seamlessly: the predecessor's LAST drip and the
                # successor's FIRST drip should land on the same day, so
                # that the successor's normal weekly cadence then produces
                # its second drip a week later - not two weeks later.
                # promote_show_internal only creates the row (current_episode
                # = 0, last_run_date = NULL); left alone, this new row won't
                # be picked up until the next scheduled pass whose weekday
                # matches ITS OWN release days, which - since the queue form
                # defaults those to match the predecessor's - is a further 7
                # days out, on top of the week already spent in cooldown.
                # Dripping it once, right here, closes that gap. Only
                # after_show entries get this: a date-triggered entry was
                # given an explicit start date on purpose, so it should wait
                # for its own configured release day rather than jump the
                # queue the moment that date arrives.
                if entry['trigger_type'] == 'after_show':
                    new_row = conn.execute(
                        f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (new_show_id,)
                    ).fetchone()
                    if new_row:
                        try:
                            drip_result = process_show_drip(conn, dict(new_row))
                            conn.commit()
                            log.info(
                                "'%s': immediate first drip after taking over the queue slot - %s",
                                entry['show_name'], drip_result
                            )
                        except Exception as e:
                            # Not fatal to the promotion itself - the row
                            # already exists and will pick up normally on its
                            # own next matching release day if this fails.
                            conn.rollback()
                            log.error(
                                "'%s': immediate first drip failed (%s) - will pick up on its own next scheduled release day instead.",
                                entry['show_name'], e
                            )
            else:
                # Left untriggered deliberately - see docstring. Logged loudly
                # so a persistently-missing pool folder doesn't go unnoticed.
                log.warning(
                    "Queued show '%s' could not be promoted yet: %s. Will retry.",
                    entry['show_name'], message
                )
                fired.append((entry['show_name'], False, message))

    return fired


def up_next_attention(shows=None):
    """Shows the dashboard bell should flag: finished, or inside the window
    where Up Next picks a successor (a week; three weeks when picking is
    switched off), and still with nothing lined up to follow. With picking on
    that means the list has nothing that fits, so the fix is on the Up Next
    page. A show you put on hold is left alone."""
    window = AUTO_QUEUE_DAYS_AHEAD if get_setting('auto_queue_enabled', '1') == '1' else 21
    with closing(get_db()) as conn:
        held = {r['show_id'] for r in conn.execute(
            f"SELECT show_id FROM {UP_NEXT_SLOTS_TABLE} WHERE state = 'hold'").fetchall()}
    return [e for e in shows_ending_without_successor(days=window, shows=shows) if e['id'] not in held]


def get_queue_for_show(show_id):
    """Every queue entry that will fire when this specific show finishes -
    for display on the series detail page."""
    with closing(get_db()) as conn:
        rows = conn.execute(
            f"SELECT * FROM {QUEUE_TABLE} WHERE trigger_type = 'after_show' "
            f"AND trigger_show_id = ? AND triggered_at IS NULL ORDER BY created_at",
            (show_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def queue_successor(anchor_id, show_name, auto=False):
    """Queues pool show `show_name` to start when show `anchor_id` finishes,
    on the best days: the lightest of your week (the finishing show's days
    count as free, other queued shows' days as taken), keeping the same
    number of drop days and episodes per drop as the show it follows.
    Returns {'entry_id', 'release_days', 'days_text', 'reason'} or raises
    ValueError with a message fit to show the user."""
    try:
        safe_show_path(POOL_DIR, show_name)
    except ValueError as e:
        raise ValueError(str(e))
    if not find_pool_for(show_name):
        raise ValueError(f"'{show_name}' was not found in the pool directory")
    with closing(get_db()) as conn:
        anchor = conn.execute(f"SELECT release_days, episodes_per_drop FROM {TABLE_NAME} WHERE id = ?", (anchor_id,)).fetchone()
        if not anchor:
            raise ValueError("Show not found")
        genres = []
        try:
            tvdb_id = resolve_pool_folder_tvdb_id(conn, show_name)
            if tvdb_id:
                genres = get_genre_data_for_tvdb_id(conn, tvdb_id).get('genres', [])
        except Exception as e:
            log.warning("Genres unavailable for '%s' while picking a day: %s", show_name, e)
        taken = []
        for q in conn.execute(f"SELECT release_days FROM {QUEUE_TABLE} WHERE triggered_at IS NULL").fetchall():
            taken += parse_release_days(q['release_days'])
        anchor_days = parse_release_days(anchor['release_days'] or '0') or [0]
        chosen, reasons = [], []
        for _ in range(len(anchor_days)):
            day, reason = suggest_release_day(genres, exclude_ids={anchor_id}, prefer_days=anchor_days, extra_days=taken + chosen)
            if day in chosen:
                break
            chosen.append(day)
            reasons.append(reason)
        chosen.sort()
        release_days = ','.join(str(d) for d in chosen)
        cur = conn.execute(
            f"""INSERT INTO {QUEUE_TABLE}
                (show_name, trigger_type, trigger_show_id, trigger_date, release_days, episodes_per_drop, created_at, auto)
                VALUES (?, 'after_show', ?, NULL, ?, ?, ?, ?)""",
            (show_name, anchor_id, release_days, anchor['episodes_per_drop'] or 1, now_local().isoformat(), 1 if auto else 0))
        name = conn.execute(f"SELECT show_name FROM {TABLE_NAME} WHERE id = ?", (anchor_id,)).fetchone()['show_name']
        days_text = ' & '.join(WEEKDAY_NAMES[d] for d in chosen)
        log_history(conn, anchor_id, show_name, 'queued',
                    f"{'Auto-queued' if auto else 'Queued'} after {name}, dropping {days_text} ({reasons[0]})")
        conn.commit()
        return {'entry_id': cur.lastrowid, 'release_days': release_days, 'days_text': days_text, 'reason': reasons[0]}


AUTO_QUEUE_DAYS_AHEAD = 7


def run_auto_queue():
    """Fills every slot that ends within a week (or has finished) from the Up
    Next list. Returns [(ending show, picked show, days_text)]."""
    import_legacy_queue()
    with closing(get_db()) as conn:
        # forget slot notes for shows that have gone
        conn.execute(f"DELETE FROM {UP_NEXT_SLOTS_TABLE} WHERE NOT EXISTS (SELECT 1 FROM {TABLE_NAME} t "
                     f"WHERE t.id = {UP_NEXT_SLOTS_TABLE}.show_id AND t.show_name = {UP_NEXT_SLOTS_TABLE}.show_name)")
        conn.commit()
    if get_setting('auto_queue_enabled', '1') != '1':
        return []
    done = []
    for e in shows_ending_without_successor(days=AUTO_QUEUE_DAYS_AHEAD):
        shows = load_shows()
        anchor = next((sh for sh in shows if sh['id'] == e['id']), None)
        if not anchor:
            continue
        with closing(get_db()) as conn:
            slot = conn.execute(f"SELECT state FROM {UP_NEXT_SLOTS_TABLE} WHERE show_id = ?", (e['id'],)).fetchone()
        if slot and slot['state'] == 'hold':
            continue
        choice = choose_from_up_next(anchor, shows)
        if not choice['name']:
            if not slot:
                with closing(get_db()) as conn:
                    conn.execute(f"INSERT OR REPLACE INTO {UP_NEXT_SLOTS_TABLE} (show_id, show_name, state) VALUES (?, ?, 'asked')",
                                 (e['id'], e['name']))
                    conn.commit()
                send_notification('queued', f"❔ Nothing on your Up Next list to follow '{e['name']}'. "
                                            f"Open Up Next to approve a suggestion.")
            continue
        try:
            res = assign_up_next(anchor['id'], choice['name'], auto=True, choice=choice)
        except ValueError as err:
            log.warning("Up Next could not line up '%s': %s", choice['name'], err)
            continue
        done.append((e['name'], choice['name'], res['days_text']))
        send_notification('queued', f"➕ '{choice['name']}' will follow '{e['name']}' (drops {res['days_text']}). "
                                    f"{choice['why']} Swap or undo it on the Up Next page.")
    return done


# ---------------------------------------------------------------------------
# Up Next: one ranked list for every show. When a show is about to end, the
# highest-ranked entry that does not clash with what else will be running is
# lined up in show_queue, on the day with the least viewing time.
# ---------------------------------------------------------------------------

UP_NEXT_SAME_GENRE_LIMIT = 2      # a third running show of one kind clashes
UP_NEXT_MAX_FORM_SHARE = 0.75     # animation or live action above this clashes
UP_NEXT_LONG_MINUTES = 35
UP_NEXT_DEFAULT_MINUTES = 40
UP_NEXT_GENERIC_MIN_SAMPLE = 6    # too few cached shows to call a genre generic
ANIMATION_GENRES = {'animation', 'anime'}


def _generic_genres(conn):
    """Genres on more than half of the cached pool say nothing about likeness."""
    rows = conn.execute(
        f"SELECT g.genres FROM {POOL_TVDB_CACHE_TABLE} p JOIN {TVDB_GENRE_CACHE_TABLE} g ON g.tvdb_id = p.tvdb_id").fetchall()
    if len(rows) < UP_NEXT_GENERIC_MIN_SAMPLE:
        return set()
    counts = {}
    for r in rows:
        for genre in filter(None, r['genres'].split(',')):
            counts[genre] = counts.get(genre, 0) + 1
    return {g for g, n in counts.items() if n / len(rows) > GENERIC_GENRE_THRESHOLD}


def _show_facts(conn, name, tvdb_id, animated):
    genres, runtime = set(), None
    if tvdb_id:
        try:
            genres = set(get_genre_data_for_tvdb_id(conn, tvdb_id).get('genres', []))
            runtime = (get_profile_for_tvdb_id(conn, tvdb_id) or {}).get('runtime')
        except Exception as e:
            log.warning("TVDB details unavailable for '%s': %s", name, e)
    return {'name': name, 'genres': genres, 'runtime': runtime,
            'animated': animated or bool({g.lower() for g in genres} & ANIMATION_GENRES)}


def _pool_facts(conn, name):
    tvdb_id = None
    try:
        tvdb_id = resolve_pool_folder_tvdb_id(conn, name)
    except Exception as e:
        log.warning("Could not match '%s' on TVDB: %s", name, e)
    mark = get_pool_marks(conn).get(name.lower(), {})
    in_animation_pool = bool(ANIMATION_POOL_DIR) and find_pool_for(name) == pool_dirs()[-1] and len(pool_dirs()) > 1
    return _show_facts(conn, name, tvdb_id, bool(mark.get('animation')) or in_animation_pool)


def _running_lineup(conn, anchor, shows, extra=()):
    """What will be on alongside a show that starts when `anchor` ends: active
    shows still running by then, plus everything already lined up. `extra` is
    [(facts, days, per_drop)] for picks being previewed but not saved."""
    starts = _suggestion_start_date(anchor, None, today_local())
    queued = conn.execute(
        f"SELECT show_name, trigger_show_id, release_days, episodes_per_drop FROM {QUEUE_TABLE} WHERE triggered_at IS NULL").fetchall()
    replaced = {q['trigger_show_id'] for q in queued if q['trigger_show_id']}
    lineup = []
    for sh in shows:
        if sh['id'] == anchor['id'] or sh['paused'] or sh['completed_at']:
            continue
        end = sh.get('estimated_end')
        if end and end <= starts and (sh['id'] in replaced or end < starts):
            continue
        f = _show_facts(conn, sh['show_name'], sh.get('tvdb_id'), show_is_animated(sh))
        f.update(days=parse_release_days(sh['release_days']), per_drop=sh['episodes_per_drop'] or 1)
        lineup.append(f)
    for q in queued:
        if q['trigger_show_id'] == anchor['id']:
            continue
        f = _pool_facts(conn, q['show_name'])
        f.update(days=parse_release_days(q['release_days']), per_drop=q['episodes_per_drop'] or 1)
        lineup.append(f)
    for facts, days, per_drop in extra:
        lineup.append(dict(facts, days=days, per_drop=per_drop))
    return lineup


def _clash_reason(cand, lineup, generic):
    """Why `cand` would be too much of the same thing, or None."""
    return _genre_clash(cand, lineup, generic) or _form_clash(cand, lineup)


def _genre_clash(cand, lineup, generic):
    for genre in sorted(cand['genres'] - generic):
        if genre.lower() in ANIMATION_GENRES:
            continue
        same = [s['name'] for s in lineup if genre in s['genres']]
        if len(same) >= UP_NEXT_SAME_GENRE_LIMIT:
            return f"would be {genre.lower()} show number {len(same) + 1}, alongside {' and '.join(same[:2])}"
    return None


def _form_clash(cand, lineup):
    total = len(lineup) + 1
    alike = 1 + sum(1 for s in lineup if s['animated'] == cand['animated'])
    if total >= 3 and alike / total > UP_NEXT_MAX_FORM_SHARE:
        kind = 'animated' if cand['animated'] else 'live action'
        return f"would make {alike} of {total} running shows {kind}"
    return None


def _one_length_only(cand, lineup):
    """True when adding cand leaves every running show long, or every one short."""
    lengths = [s['runtime'] > UP_NEXT_LONG_MINUTES for s in lineup if s['runtime']]
    return bool(cand['runtime']) and len(lengths) >= 2 and set(lengths) == {cand['runtime'] > UP_NEXT_LONG_MINUTES}


def _best_days(cand, lineup, count, per_drop, prefer):
    """`count` weekdays with the least viewing time, then the fewest shows of a
    shared genre. Returns (days, reason)."""
    known = sorted(s['runtime'] for s in lineup if s['runtime'])
    fallback = known[len(known) // 2] if known else UP_NEXT_DEFAULT_MINUTES
    minutes, alike = [0] * 7, [0] * 7
    for s in lineup:
        for d in s['days']:
            minutes[d] += (s['runtime'] or fallback) * s['per_drop']
            alike[d] += bool(s['genres'] & cand['genres'])
    chosen = sorted(sorted(range(7), key=lambda d: (minutes[d], alike[d], d not in prefer, d))[:max(1, min(count, 7))])
    first = chosen[0]
    names = ' & '.join(WEEKDAY_NAMES[d] for d in chosen)
    load = f"about {minutes[first]} min already on {WEEKDAY_NAMES[first]}" if minutes[first] else "nothing else on then"
    return chosen, f"{names}: {load}."


def get_up_next():
    with closing(get_db()) as conn:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM {UP_NEXT_TABLE} ORDER BY position, added_at").fetchall()]


def choose_from_up_next(anchor, shows, extra=(), taken=()):
    """Which list entry should follow `anchor`. Nothing is saved. Returns
    {'name' (None if nothing is available), 'why', 'skipped': [{name, why}],
    'days', 'days_reason', 'per_drop', 'facts', 'forced'}."""
    with closing(get_db()) as conn:
        busy = {r['show_name'].lower() for r in conn.execute(
            f"SELECT show_name FROM {QUEUE_TABLE} WHERE triggered_at IS NULL "
            f"AND (trigger_show_id IS NULL OR trigger_show_id != ?)", (anchor['id'],)).fetchall()}
        busy |= {sh['show_name'].lower() for sh in shows} | {n.lower() for n in taken}
        generic = _generic_genres(conn)
        lineup = _running_lineup(conn, anchor, shows, extra)
        fits, clashed = [], []
        for item in get_up_next():
            if item['name_key'] in busy or not find_pool_for(item['show_name']):
                continue
            facts = _pool_facts(conn, item['show_name'])
            reason = _clash_reason(facts, lineup, generic)
            if reason:
                clashed.append((item, facts, reason))
            else:
                fits.append((item, facts))
                if len(fits) == 2:
                    break
    skipped = [{'name': i['show_name'], 'why': r} for i, _f, r in clashed]
    forced = False
    # Too much of one form matters less than a third show of one genre: if
    # nothing passes both, the highest one that only upsets the mix goes.
    mix_only = next((c for c in clashed if not _genre_clash(c[1], lineup, generic)), None)
    if fits:
        item, facts = fits[0]
        why = "Next on your list that fits."
        if len(fits) == 2 and _one_length_only(facts, lineup) and not _one_length_only(fits[1][1], lineup):
            skipped.append({'name': item['show_name'], 'why': 'the next one down mixes up episode lengths better'})
            item, facts = fits[1]
            why = "Chosen for a mix of episode lengths."
    elif mix_only:
        item, facts, reason = mix_only
        why = f"Highest on your list without a genre clash, though it {reason}."
        skipped = [x for x in skipped if x['name'] != item['show_name']]
    elif clashed:
        item, facts, reason = clashed[0]
        forced, why = True, f"Everything on your list clashes, so your top choice goes ({reason})."
        skipped = skipped[1:]
    else:
        return {'name': None, 'why': 'Nothing on your list is available.', 'skipped': [], 'forced': False}
    per_drop = item['episodes_per_drop'] or anchor['episodes_per_drop'] or 1
    prefer = parse_release_days(anchor['release_days'])
    days, days_reason = _best_days(facts, lineup, len(prefer), per_drop, prefer)
    return {'name': item['show_name'], 'why': why, 'skipped': skipped, 'forced': forced,
            'days': days, 'days_reason': days_reason, 'per_drop': per_drop, 'facts': facts}


def assign_up_next(anchor_id, show_name, auto=False, choice=None):
    """Lines `show_name` up to start when show `anchor_id` ends, replacing
    whatever was lined up. Raises ValueError with a message for the user."""
    safe_show_path(POOL_DIR, show_name)
    if not find_pool_for(show_name):
        raise ValueError(f"'{show_name}' was not found in the pool directory")
    shows = load_shows()
    anchor = next((sh for sh in shows if sh['id'] == anchor_id), None)
    if not anchor:
        raise ValueError("Show not found")
    if any(sh['show_name'].lower() == show_name.lower() for sh in shows):
        raise ValueError(f"'{show_name}' is already dripping")
    with closing(get_db()) as conn:
        elsewhere = conn.execute(
            f"SELECT 1 FROM {QUEUE_TABLE} WHERE triggered_at IS NULL AND lower(show_name) = lower(?) "
            f"AND (trigger_show_id IS NULL OR trigger_show_id != ?)", (show_name, anchor_id)).fetchone()
        if elsewhere:
            raise ValueError(f"'{show_name}' is already lined up elsewhere")
        if choice is None:       # picked by hand: only the day needs working out
            item = conn.execute(f"SELECT episodes_per_drop FROM {UP_NEXT_TABLE} WHERE name_key = ?",
                                (show_name.lower(),)).fetchone()
            facts = _pool_facts(conn, show_name)
            lineup = _running_lineup(conn, anchor, shows)
            per_drop = (item['episodes_per_drop'] if item else None) or anchor['episodes_per_drop'] or 1
            prefer = parse_release_days(anchor['release_days'])
            days, days_reason = _best_days(facts, lineup, len(prefer), per_drop, prefer)
            clash = _clash_reason(facts, lineup, _generic_genres(conn))
            choice = {'why': 'You chose this.' + (f" Heads up: it {clash}." if clash else ''),
                      'days': days, 'days_reason': days_reason, 'per_drop': per_drop, 'skipped': []}
        release_days = ','.join(str(d) for d in choice['days'])
        note = ' '.join([choice['why'], choice['days_reason']] +
                        [f"Skipped {x['name']}: {x['why']}." for x in choice['skipped']])
        conn.execute(f"DELETE FROM {QUEUE_TABLE} WHERE trigger_type = 'after_show' AND trigger_show_id = ? "
                     f"AND triggered_at IS NULL", (anchor_id,))
        conn.execute(f"DELETE FROM {UP_NEXT_SLOTS_TABLE} WHERE show_id = ?", (anchor_id,))
        conn.execute(
            f"""INSERT INTO {QUEUE_TABLE}
                (show_name, trigger_type, trigger_show_id, trigger_date, release_days, episodes_per_drop, created_at, auto, note)
                VALUES (?, 'after_show', ?, NULL, ?, ?, ?, ?, ?)""",
            (show_name, anchor_id, release_days, choice['per_drop'], now_local().isoformat(), 1 if auto else 0, note))
        days_text = ' & '.join(WEEKDAY_NAMES[d] for d in choice['days'])
        log_history(conn, anchor_id, show_name, 'queued',
                    f"{'Up Next picked this' if auto else 'Queued'} to follow {anchor['show_name']}, dropping {days_text}")
        conn.commit()
    return {'days_text': days_text, 'release_days': release_days, 'note': note}


def add_to_up_next(show_name, episodes_per_drop=None):
    """Adds a pool show to the bottom of the list. False if already on it."""
    safe_show_path(POOL_DIR, show_name)
    if not find_pool_for(show_name):
        raise ValueError(f"'{show_name}' was not found in the pool directory")
    with closing(get_db()) as conn:
        cur = conn.execute(
            f"INSERT OR IGNORE INTO {UP_NEXT_TABLE} (name_key, show_name, position, episodes_per_drop, added_at) "
            f"VALUES (?, ?, (SELECT COALESCE(MAX(position), 0) + 1 FROM {UP_NEXT_TABLE}), ?, ?)",
            (show_name.lower(), show_name, episodes_per_drop, now_local().isoformat()))
        conn.commit()
        return cur.rowcount > 0


def import_legacy_queue():
    """Once, after upgrading: per-show queue entries join the list, ordered by
    which show ends first. Ones due within a week stay lined up as well."""
    if get_setting('up_next_import_pending', '0') != '1':
        return
    shows = {sh['id']: sh for sh in load_shows()}
    horizon = today_local() + timedelta(days=AUTO_QUEUE_DAYS_AHEAD)
    with closing(get_db()) as conn:
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM {QUEUE_TABLE} WHERE trigger_type = 'after_show' AND triggered_at IS NULL").fetchall()]

    def ends(row):
        sh = shows.get(row['trigger_show_id'])
        if not sh or sh['paused']:
            return date.max
        return date.min if sh['completed_at'] else (sh.get('estimated_end') or date.max)

    for row in sorted(rows, key=lambda r: (ends(r), r['created_at'])):
        if not find_pool_for(row['show_name']):
            continue                  # leave it where it is rather than lose it
        add_to_up_next(row['show_name'], row['episodes_per_drop'])
        sh = shows.get(row['trigger_show_id'])
        if sh and ends(row) > horizon:
            with closing(get_db()) as conn:
                conn.execute(f"DELETE FROM {QUEUE_TABLE} WHERE id = ?", (row['id'],))
                conn.commit()
    set_setting('up_next_import_pending', '0')


def build_up_next_view(days_ahead=60):
    """Everything the Up Next page shows. Saves nothing (bar the one-off
    import). Slots with no pick yet get a preview of what would be chosen."""
    import_legacy_queue()
    shows = load_shows()
    with closing(get_db()) as conn:
        pending = [dict(r) for r in conn.execute(
            f"SELECT * FROM {QUEUE_TABLE} WHERE triggered_at IS NULL ORDER BY created_at").fetchall()]
        held = {r['show_id'] for r in conn.execute(
            f"SELECT show_id FROM {UP_NEXT_SLOTS_TABLE} WHERE state = 'hold'").fetchall()}
    auto_on = get_setting('auto_queue_enabled', '1') == '1'
    today = today_local()
    ending = []
    for sh in shows:
        end = sh.get('estimated_end')
        if sh['paused']:
            continue
        if sh['completed_at'] or (end and end <= today + timedelta(days=days_ahead)):
            ending.append(sh)
    ending.sort(key=lambda sh: (not sh['completed_at'], sh.get('estimated_end') or today, sh['show_name'].lower()))

    slots, extra, taken = [], [], []
    for sh in ending:
        picks = [q for q in pending if q['trigger_type'] == 'after_show' and q['trigger_show_id'] == sh['id']]
        slot = {'id': sh['id'], 'name': sh['show_name'], 'finished': bool(sh['completed_at']),
                'ends': None if sh['completed_at'] or not sh.get('estimated_end') else sh['estimated_end'].isoformat(),
                'held': sh['id'] in held, 'preview': None,
                'picks': [{'entry_id': q['id'], 'name': q['show_name'], 'auto': bool(q['auto']), 'note': q.get('note') or '',
                           'days': format_release_days(q['release_days'])} for q in picks]}
        if not picks and not slot['held']:
            c = choose_from_up_next(sh, shows, extra=extra, taken=taken)
            if c['name']:
                taken.append(c['name'])
                extra.append((c['facts'], c['days'], c['per_drop']))
                slot['preview'] = {'name': c['name'], 'why': c['why'], 'days': format_release_days(','.join(map(str, c['days']))),
                                   'days_reason': c['days_reason'], 'skipped': c['skipped']}
        slots.append(slot)

    names = {sh['id']: sh['show_name'] for sh in shows}
    lined = {q['show_name'].lower(): q for q in pending}
    items = []
    for item in get_up_next():
        q = lined.get(item['name_key'])
        status = ''
        if q:
            status = f"starts {q['trigger_date']}" if q['trigger_type'] == 'date' else \
                f"follows {names.get(q['trigger_show_id'], 'a finished show')}"
        elif not find_pool_for(item['show_name']):
            status = 'not in the pool right now'
        items.append({'name': item['show_name'], 'status': status, 'lined_up': bool(q)})
    return {'status': 'success', 'auto': auto_on, 'notice_days': AUTO_QUEUE_DAYS_AHEAD, 'slots': slots, 'items': items,
            'dated': [{'entry_id': q['id'], 'name': q['show_name'], 'date': q['trigger_date'],
                       'days': format_release_days(q['release_days'])} for q in pending if q['trigger_type'] == 'date']}


def build_up_next_ideas(filters, today=None):
    """Pool shows to put on the list: a few per ending show that would fit its
    slot ('gaps'), and everything else, filtered."""
    today = today or today_local()
    view = build_up_next_view(days_ahead=21)
    shows = load_shows()
    by_id = {sh['id']: sh for sh in shows}
    with closing(get_db()) as conn:
        open_ids = [s['id'] for s in view['slots'] if not s['picks']]
        ctx = _build_suggestion_context(conn, today, set(open_ids))
        generic = _generic_genres(conn)

        def card(c, why):
            found = find_pool_for(c['name'])
            profile = get_profile_for_tvdb_id(conn, c['tvdb_id'], allow_fetch=False) or {}
            return {'name': c['name'], 'poster_url': c['poster_url'], 'genres': sorted(c['genres']),
                    'episodes': count_video_files(os.path.join(found, c['name'])) if found else 0,
                    'status': profile.get('status') or '', 'why': why,
                    'animated': _pool_facts(conn, c['name'])['animated']}

        everything, cards = [], {}
        for c in sorted(ctx['candidates'], key=lambda c: (not c['shortlisted'], -c['taste'], c['name'].lower())):
            why = []
            if c['shortlisted']:
                why.append('on your shortlist')
            if c['taste'] > 0.4:
                why.append('fits what you watch')
            fresh = sorted(c['distinct'] - (set().union(*ctx['lineup']) if ctx['lineup'] else set()))
            if fresh and ctx['lineup']:
                why.append('adds ' + ', '.join(fresh[:2]) + ' to your week')
            cards[c['name']] = card(c, why)
            everything.append(cards[c['name']])

        gaps, offered = [], set()
        for slot in view['slots']:
            if slot['picks'] or slot['id'] not in by_id:
                continue
            lineup = _running_lineup(conn, by_id[slot['id']], shows)
            fits = [x for x in everything if x['name'] not in offered
                    and not _clash_reason(_pool_facts(conn, x['name']), lineup, generic)][:4]
            offered |= {x['name'] for x in fits}
            gaps.append({'show': slot['name'], 'ends': slot['ends'], 'finished': slot['finished'],
                         'ideas': [dict(x, why=['fits alongside what will be running'] + x['why']) for x in fits]})

    def keep(x):
        if filters.get('genre') and filters['genre'] not in x['genres']:
            return False
        if filters.get('status') and x['status'] != filters['status']:
            return False
        if filters.get('form') and x['animated'] != (filters['form'] == 'animation'):
            return False
        n, length = x['episodes'], filters.get('length')
        return not length or {'short': n <= 20, 'medium': 20 < n <= 60, 'long': n > 60}.get(length, True)

    return {'status': 'success', 'gaps': gaps, 'ideas': [x for x in everything if keep(x)],
            'genres': sorted({g for x in everything for g in x['genres']}),
            'unindexed': ctx['unindexed'], 'hidden': ctx['hidden']}


@app.route('/up-next')
def up_next_page():
    return render_template('up_next.html', active_tab='upnext', view='list')


@app.route('/up-next/ideas')
def up_next_ideas_page():
    return render_template('up_next.html', active_tab='upnext', view='ideas')


@app.route('/api/up-next', methods=['GET'])
def api_up_next():
    return jsonify(build_up_next_view())


@app.route('/api/up-next/ideas', methods=['GET'])
def api_up_next_ideas():
    return jsonify(build_up_next_ideas({k: request.args.get(k, '') for k in ('genre', 'status', 'form', 'length')}))


@app.route('/api/up-next/<action>', methods=['POST'])
def api_up_next_action(action):
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()

    def fail(message, code=400):
        return jsonify({"status": "error", "message": message}), code

    try:
        import_legacy_queue()
        if action in ('add', 'remove', 'move', 'assign', 'schedule') and not name:
            return fail('name is required')
        if action == 'add':
            added = add_to_up_next(name)
            message = f"'{name}' added to Up Next." if added else f"'{name}' is already on Up Next."
        elif action == 'remove':
            with closing(get_db()) as conn:
                conn.execute(f"DELETE FROM {UP_NEXT_TABLE} WHERE name_key = ?", (name.lower(),))
                conn.execute(f"DELETE FROM {QUEUE_TABLE} WHERE lower(show_name) = lower(?) AND triggered_at IS NULL", (name,))
                conn.commit()
            message = f"'{name}' removed from Up Next."
        elif action == 'move':
            order = [i['name_key'] for i in get_up_next()]
            if name.lower() not in order:
                return fail('not on the list', 404)
            at = order.index(name.lower())
            to = max(0, min(len(order) - 1, at + (-1 if data.get('direction') == 'up' else 1)))
            order.insert(to, order.pop(at))
            with closing(get_db()) as conn:
                conn.executemany(f"UPDATE {UP_NEXT_TABLE} SET position = ? WHERE name_key = ?",
                                 [(n, key) for n, key in enumerate(order, 1)])
                conn.commit()
            message = ''
        elif action == 'assign':
            res = assign_up_next(int(data.get('show_id') or 0), name)
            message = f"'{name}' lined up - drops {res['days_text']}."
        elif action in ('undo', 'resume'):
            show_id = int(data.get('show_id') or 0)
            with closing(get_db()) as conn:
                show = conn.execute(f"SELECT show_name FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
                if not show:
                    return fail('Show not found', 404)
                if action == 'undo':
                    conn.execute(f"DELETE FROM {QUEUE_TABLE} WHERE trigger_type = 'after_show' AND trigger_show_id = ? "
                                 f"AND triggered_at IS NULL", (show_id,))
                    conn.execute(f"INSERT OR REPLACE INTO {UP_NEXT_SLOTS_TABLE} (show_id, show_name, state) VALUES (?, ?, 'hold')",
                                 (show_id, show['show_name']))
                    message = f"Nothing will follow '{show['show_name']}' unless you choose it."
                else:
                    conn.execute(f"DELETE FROM {UP_NEXT_SLOTS_TABLE} WHERE show_id = ?", (show_id,))
                    message = "Picking is back on for this one."
                conn.commit()
        elif action == 'schedule':
            start = parse_target_date(data.get('date'))
            if not start or start < today_local():
                return fail('pick a date from today onwards')
            add_to_up_next(name)
            with closing(get_db()) as conn:
                if conn.execute(f"SELECT 1 FROM {QUEUE_TABLE} WHERE lower(show_name) = lower(?) AND triggered_at IS NULL",
                                (name,)).fetchone():
                    return fail(f"'{name}' is already lined up")
                day, _reason = suggest_release_day()
                conn.execute(f"INSERT INTO {QUEUE_TABLE} (show_name, trigger_type, trigger_date, release_days, "
                             f"episodes_per_drop, created_at) VALUES (?, 'date', ?, ?, 1, ?)",
                             (name, start.isoformat(), str(day), now_local().isoformat()))
                conn.commit()
            message = f"'{name}' starts {start.isoformat()}, dropping {WEEKDAY_NAMES[day]}."
        else:
            return fail('unknown action', 404)
    except ValueError as e:
        return fail(str(e))
    return jsonify({"status": "success", "message": message})


def series_known_ended(show):
    """Whether we KNOW this series has finished airing, so there is no point
    waiting out a cooldown for new episodes. Sonarr is asked first (it's the
    thing that would download new episodes), then TVDB. Returns
    (ended: bool, source: str|None); (False, None) means 'can't tell', which
    keeps the normal cooldown."""
    base = get_setting('sonarr_url', '').strip().rstrip('/')
    key = get_setting('sonarr_api_key', '').strip()
    if base and key:
        try:
            series, _how, _n = sonarr_match_series(
                sonarr_fetch_series(base, key), show['show_name'], show.get('tvdb_id'),
                sonarr_translate_path(sonarr_track_path(show)))
            status = ((series or {}).get('status') or '').lower()
            if status == 'ended':
                return True, 'Sonarr'
            if status in ('continuing', 'upcoming'):
                return False, 'Sonarr'
        except (requests.RequestException, ValueError) as e:
            log.warning("Could not ask Sonarr whether '%s' has ended: %s", show['show_name'], e)
    if show.get('tvdb_id') and get_setting('tvdb_api_key', '').strip():
        status, _err = tvdb_get_series_status(show['tvdb_id'])
        if status == 'ended':
            return True, 'TVDB'
        if status:
            return False, 'TVDB'
    return False, None


def _graduate_show(conn, show):
    """Sends a finished show's folders back to the pool and removes it from
    the active list. Returns the result message. On a file lock the row is
    kept so the next cycle retries."""
    show_name = show['show_name']
    cursor = conn.cursor()
    log.info("'%s' finished its cooldown - graduating back to the pool.", show_name)
    dest = os.path.join(return_pool_dir(show), show_name)
    # Specials ride along here: they were never dripped, but
    # merge_directory sweeps the whole vault folder, so they rejoin
    # the show in the pool rather than being stranded.
    r1 = merge_directory(show['plex_path'], dest)
    r2 = merge_directory(show['vault_path'], dest)
    problems = r1['failures'] + r2['failures']
    conflicts = r1['conflicts'] + r2['conflicts']

    if problems:
        # Don't delete the row - the show still has files in the old
        # locations and needs to be retried, not forgotten.
        msg = (f"'{show_name}' could not fully graduate - "
               f"{len(problems)} file(s) locked. Will retry next cycle.")
        log.error(msg)
        log_history(conn, show['id'], show_name, 'failed', msg)
        return msg

    detail = f"Returned to {dest}"
    if conflicts:
        detail += f" ({len(conflicts)} filename conflict(s) parked in {CONFLICTS_DIRNAME})"
    clear_dripped(conn, show['id'])
    cursor.execute(f"DELETE FROM {TABLE_NAME} WHERE id = ?", (show['id'],))
    log_history(conn, show['id'], show_name, 'graduated', detail)
    trigger_plex_refresh()
    msg = f"'{show_name}' graduated back to {dest}"
    send_notification('graduated', f"🎉 '{show_name}' finished its full run and is back in your main library.", poster_url=show.get('poster_url'))
    conn.commit()
    sync_sonarr_path_async(show['id'], show_name, show.get('tvdb_id'), sonarr_track_path(show), dest)
    check_and_advance_queue(trigger_show_id=show['id'])
    return msg


def process_show_drip(conn, show, skip_cooldown=False):
    """Runs one show's weekly step: either drip the next batch of episodes
    from vault -> plex, mark it complete when the vault runs dry, or (one
    cycle later) graduate the finished show back to the main pool.

    skip_cooldown=True sends a finished show straight back without waiting
    out the cooldown (used when the series is known to have ended, or when
    you press 'return to pool now')."""
    show_name = show['show_name']
    cursor = conn.cursor()

    dripped = get_dripped_set(conn, show['id'])
    excluded = get_excluded_set(conn, show['id'])

    if show['completed_at']:
        # Before graduating, double-check the vault hasn't gained episodes
        # since cooldown started (e.g. paths were repaired, or someone added
        # more episodes manually). This is what should have caught the
        # White Lotus false-cooldown incident automatically - and now does,
        # because it no longer inherits the watermark comparison that made
        # below-pointer episodes invisible to this check too.
        recheck_remaining = remaining_episode_files(show['vault_path'], dripped, excluded)
        if recheck_remaining:
            log.info("'%s' was in cooldown but the vault now has episodes again - resuming instead of graduating.", show_name)
            cursor.execute(f"UPDATE {TABLE_NAME} SET completed_at = NULL WHERE id = ?", (show['id'],))
            show = dict(show)
            show['completed_at'] = None
            log_history(conn, show['id'], show_name, 'resumed', 'Episodes reappeared in vault - cooldown cancelled')
        elif not skip_cooldown and (cooldown_graduation_date(show['completed_at']) or today_local()) > today_local():
            # Still inside the cooldown grace window - a show that's airing on
            # its own schedule may yet gain episodes (the nightly cooldown
            # check will resume it if so).
            ready = cooldown_graduation_date(show['completed_at'])
            return f"'{show_name}' is cooling down until {ready.isoformat()} before returning to the pool"
        else:
            # Cooldown grace period is over (or skipped) - this run sends the
            # whole show back to the pool.
            return _graduate_show(conn, show)

    target_eps, batch = compute_next_batch(
        show['vault_path'], dripped, show['episodes_per_drop'], excluded
    )

    if not target_eps:
        log.info("'%s' has no more episodes in the vault - starting cooldown.", show_name)
        cursor.execute(
            f"UPDATE {TABLE_NAME} SET completed_at = ?, last_run_date = ? WHERE id = ?",
            (now_local().isoformat(), today_local().isoformat(), show['id'])
        )
        ended, source = series_known_ended(show)
        if ended:
            # The wait exists to catch a weekly show gaining episodes. This
            # series has finished airing, so there is nothing to wait for.
            log_history(conn, show['id'], show_name, 'cooldown',
                        f"No episodes left in the vault - {source} says the series has ended, so skipping the cooldown wait")
            conn.commit()
            show = dict(show)
            show['completed_at'] = now_local().isoformat()
            msg = _graduate_show(conn, show)
            if 'could not fully graduate' in msg:
                # Files were locked: backdate the cooldown so the next run retries straight away.
                cursor.execute(f"UPDATE {TABLE_NAME} SET completed_at = ? WHERE id = ?",
                               ((now_local() - timedelta(days=get_cooldown_grace_days() + 1)).isoformat(), show['id']))
            return msg
        log_history(conn, show['id'], show_name, 'cooldown', 'No episodes left in the vault')
        send_notification('cooldown', f"⏳ '{show_name}' has no more episodes queued - it'll return to your library next cycle.", poster_url=show.get('poster_url'))
        return f"'{show_name}' has no episodes left - cooldown started"

    # episodes_per_drop counts distinct episodes, not files - an episode may
    # have several files (video + subtitles) that must move together. That
    # logic now lives in compute_next_batch, shared with preview_show_drip so
    # the two can't drift apart.
    # Moved one at a time, tracking which episodes made it in full. An
    # episode is only recorded as dripped if EVERY one of its files moved -
    # a half-moved episode (video across, subtitle locked by Plex) must stay
    # pending so the next run completes it, rather than being marked done
    # with a file left behind in the vault.
    moved_files, failed_files = [], []
    for ep in batch:
        try:
            move_file_preserving_structure(ep['abs_path'], ep['rel_path'], show['plex_path'])
            moved_files.append(ep)
        except OSError as e:
            failed_files.append((ep, e))
            log.error(
                "Could not move '%s' for '%s': %s",
                ep['rel_path'], show_name, e
            )

    failed_tags = {t for ep, _ in failed_files for t in ep['tags']}
    complete_tags = [t for t in target_eps if t not in failed_tags]

    if failed_files:
        log.warning(
            "'%s': %d file(s) failed to move (usually a Plex file lock). "
            "%d episode(s) completed and recorded; the rest stay pending.",
            show_name, len(failed_files), len(complete_tags)
        )

    if not complete_tags:
        msg = f"'{show_name}' could not drip - all {len(failed_files)} file move(s) failed"
        log_history(conn, show['id'], show_name, 'failed', msg)
        return msg

    batch = moved_files

    # Bring along show-level art/metadata, plus season-level art/metadata for
    # every season folder touched by this batch, so Plex has proper artwork
    # as soon as episodes appear rather than just bare video files.
    copy_sibling_metadata(show['vault_path'], show['plex_path'])
    touched_subdirs = {os.path.dirname(ep['rel_path']) for ep in batch if os.path.dirname(ep['rel_path'])}
    for subdir in touched_subdirs:
        copy_sibling_metadata(os.path.join(show['vault_path'], subdir), os.path.join(show['plex_path'], subdir))

    # The authoritative record. current_season/current_episode are kept in
    # step purely so the dashboard's "Current Position" column still reads
    # sensibly; nothing decides what to move from them any more.
    mark_dripped(conn, show['id'], complete_tags)
    last = max(complete_tags)
    cursor.execute(
        f"""UPDATE {TABLE_NAME}
            SET current_season = ?, current_episode = ?, last_run_date = ?
            WHERE id = ?""",
        (last[0], last[1], today_local().isoformat(), show['id'])
    )
    remove_empty_dirs(show['vault_path'])
    trigger_plex_refresh()
    label = f"S{last[0]:02d}E{last[1]:02d}"
    history_id = log_history(conn, show['id'], show_name, 'dripped', f"{label} ({len(batch)} file(s))")

    # F2 - the history row always said WHAT happened ("dripped S01E01") but
    # never WHERE the files actually went, so there was nothing to automate
    # an undo against. This records the real paths, one row per moved file,
    # linked to the history entry that describes the drip as a whole.
    for ep in batch:
        dest_path = os.path.join(show['plex_path'], ep['rel_path'])
        for season, episode in ep['tags']:
            conn.execute(
                f"""INSERT INTO {DRIP_MOVES_TABLE}
                    (history_id, show_id, season, episode, src_path, dest_path)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                (history_id, show['id'], season, episode, ep['abs_path'], dest_path)
            )

    send_notification('dripped', f"📺 '{show_name}' just dripped {label}.", poster_url=show.get('poster_url'))
    return f"'{show_name}' dripped {label} ({len(batch)} file(s))"


def replan_target_shows(conn, dry_run=False):
    """Nightly: any active show with a finish-by date that its current
    schedule would now miss (episodes arrived, runs were missed, it was
    paused for a while) is re-planned along the same dial the user chose when
    they set the date - bigger batches, more days, or both. It only ever
    tightens; a show running ahead is left alone. A date that can't be met
    even with every dial turned is left as it is (the UI flags it).
    Returns a list of (show_name, detail)."""
    changes = []
    today = today_local()
    rows = conn.execute(
        f"SELECT * FROM {TABLE_NAME} WHERE target_end_date IS NOT NULL AND plan_mode IS NOT NULL "
        f"AND completed_at IS NULL AND paused = 0"
    ).fetchall()
    load = None
    for row in rows:
        show = dict(row)
        target = parse_target_date(show['target_end_date'])
        if not target or target < today or show['plan_mode'] not in PLAN_MODES:
            continue
        dripped = get_dripped_set(conn, show['id'])
        excluded = get_excluded_set(conn, show['id'])
        remaining = len(distinct_episode_tags(
            remaining_episode_files(show['vault_path'], dripped, excluded)))
        if remaining <= 0:
            continue
        days = parse_release_days(show.get('release_days') or show.get('release_day'))
        per_drop = max(1, int(show['episodes_per_drop'] or 1))
        ran_today = show.get('last_run_date') == today.isoformat()
        end = _plan_finish(remaining, days, per_drop, ran_today)
        if end and end <= target:
            continue
        if load is None:
            load = weekday_load()
        plan = plan_for_mode(show['plan_mode'], remaining, target, days, per_drop, load, ran_today)
        if not plan:
            log.warning("'%s' can't finish by %s even after re-planning (%s).",
                        show['show_name'], target.isoformat(), show['plan_mode'])
            continue
        new_days, new_per_drop = plan
        new_end = _plan_finish(remaining, new_days, new_per_drop, ran_today)
        detail = (f"behind its {target.strftime('%-d %b')} target - now {format_release_days(','.join(map(str, new_days)))}, "
                  f"{new_per_drop} per drop, ends {new_end.strftime('%-d %b')}")
        if dry_run:
            log.info("[DRY RUN] '%s': %s", show['show_name'], detail)
            continue
        conn.execute(
            f"UPDATE {TABLE_NAME} SET release_days = ?, release_day = ?, episodes_per_drop = ? WHERE id = ?",
            (",".join(map(str, new_days)), new_days[0], new_per_drop, show['id']))
        log_history(conn, show['id'], show['show_name'], 'replanned', detail)
        conn.commit()
        log.info("'%s' re-planned: %s", show['show_name'], detail)
        send_notification('replanned', f"🗓️ '{show['show_name']}' {detail}.", poster_url=show.get('poster_url'))
        changes.append((show['show_name'], detail))
    return changes


def resume_cooled_down_shows(conn, dry_run=False):
    """Nightly check (every night, not just a show's release day): a show in
    cooldown whose vault has gained episodes - Sonarr grabbed a new weekly
    episode, say - goes back to active so it drips on its next release day.
    Returns a list of (show_name, new_episode_count)."""
    resumed = []
    rows = conn.execute(
        f"SELECT * FROM {TABLE_NAME} WHERE completed_at IS NOT NULL AND paused = 0"
    ).fetchall()
    for row in rows:
        show = dict(row)
        dripped = get_dripped_set(conn, show['id'])
        excluded = get_excluded_set(conn, show['id'])
        new_eps = distinct_episode_tags(
            remaining_episode_files(show['vault_path'], dripped, excluded)
        )
        if not new_eps:
            continue
        n = len(new_eps)
        detail = f"{n} new episode{'s' if n != 1 else ''} found - cooldown cancelled"
        if dry_run:
            log.info("[DRY RUN] '%s': %s", show['show_name'], detail)
            continue
        conn.execute(f"UPDATE {TABLE_NAME} SET completed_at = NULL WHERE id = ?", (show['id'],))
        log_history(conn, show['id'], show['show_name'], 'resumed', detail)
        conn.commit()
        log.info("'%s' gained %d episode(s) during cooldown - resuming.", show['show_name'], n)
        send_notification(
            'resumed', f"▶️ '{show['show_name']}' gained {n} new episode{'s' if n != 1 else ''} and is dripping again.",
            poster_url=show.get('poster_url'),
        )
        resumed.append((show['show_name'], n))
    return resumed


def graduate_ended_cooldown_shows(conn, dry_run=False):
    """Nightly: a show cooling down whose series is known to have ended has
    nothing left to wait for, so it goes back to the pool now rather than on
    its next release day. Returns the names graduated."""
    done = []
    rows = conn.execute(
        f"SELECT * FROM {TABLE_NAME} WHERE completed_at IS NOT NULL AND paused = 0"
    ).fetchall()
    for row in rows:
        show = dict(row)
        ended, source = series_known_ended(show)
        if not ended:
            continue
        if dry_run:
            log.info("[DRY RUN] '%s': %s says the series has ended - would return to the pool now", show['show_name'], source)
            continue
        log_history(conn, show['id'], show['show_name'], 'cooldown', f"{source} says the series has ended - skipping the rest of the cooldown")
        conn.commit()
        log.info(process_show_drip(conn, show, skip_cooldown=True))
        conn.commit()
        done.append(show['show_name'])
    return done


def run_drip_job(force_show_id=None, skip_cooldown=False):
    try:
        return _run_drip_job(force_show_id, skip_cooldown)
    finally:
        invalidate_scan_cache()


def _run_drip_job(force_show_id=None, skip_cooldown=False):
    """Scheduled entry point. Processes every show whose release_days
    includes today and that hasn't already been processed today - unless
    force_show_id is given, in which case that one show is processed
    immediately regardless of day/pause/last-run gating (manual override).

    Returns a dict describing what happened:
        {'ran': [(show_id, show_name, result_str), ...],
         'skipped': [(show_id, show_name, reason), ...],
         'errors': [(show_id, show_name, error_str), ...],
         'not_found': bool}

    Previously this returned None and every per-show exception was caught,
    logged, and discarded - so /api/drip-now could not tell the caller
    whether anything had actually happened. A nonexistent force_show_id
    matched zero rows and looped zero times, which looked identical to
    success. Both are now reported."""
    log.info("Running drip job%s...", f" (forced for show {force_show_id})" if force_show_id else "")
    started_at = now_local().isoformat()
    today_weekday = now_local().weekday()  # Monday=0 ... Sunday=6
    today_str = today_local().isoformat()

    # Missed-run notification - previously detect_missed_run() only drove a
    # dashboard banner, which you'd only see by opening Unbinge. Firing it
    # here too means the scheduled job itself can tell you it noticed a gap,
    # without needing to check the dashboard proactively.
    if force_show_id is None:
        missed = detect_missed_run()
        if missed:
            send_notification('missed_run', f"⚠ {missed}")

        # Date-triggered queue entries don't depend on another show's
        # lifecycle event, so they're checked once per scheduled run rather
        # than from any single show's drip step.
        check_and_advance_queue(trigger_show_id=None)

        run_scheduled_backup_if_due()

        # Line up replacements before this run can send a finished show away.
        if get_setting('dry_run', '0') != '1':
            try:
                run_auto_queue()
            except Exception as e:
                log.error("Up Next picking failed: %s", e)

    # Global dry-run mode. Lets someone watch a full week of scheduled
    # behaviour play out with zero files touched and zero database writes,
    # which is the safest way to trust a new install before turning it loose
    # on a real library. Reuses preview_show_drip - the exact same function
    # the Preview button calls - so dry-run mode can't drift from what
    # Preview already promises to be accurate about.
    dry_run = get_setting('dry_run', '0') == '1'

    invalidate_scan_cache()
    outcome = {'ran': [], 'skipped': [], 'errors': [], 'not_found': False}

    conn = get_db()
    try:
        if force_show_id is None:
            try:
                resume_cooled_down_shows(conn, dry_run=dry_run)
            except Exception as e:
                log.error("Cooldown wake-up check failed: %s", e)
            try:
                graduate_ended_cooldown_shows(conn, dry_run=dry_run)
            except Exception as e:
                log.error("Ended-series check failed: %s", e)
            try:
                replan_target_shows(conn, dry_run=dry_run)
            except Exception as e:
                log.error("Target-date re-plan failed: %s", e)

        if force_show_id is not None:
            rows = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (force_show_id,)).fetchall()
            if not rows:
                outcome['not_found'] = True
        else:
            rows = conn.execute(f"SELECT * FROM {TABLE_NAME}").fetchall()

        for row in rows:
            show = dict(row)
            name = show.get('show_name')

            if force_show_id is None:
                if show.get('paused'):
                    outcome['skipped'].append((show['id'], name, 'paused'))
                    continue
                days = parse_release_days(show.get('release_days') or show.get('release_day'))
                if today_weekday not in days:
                    outcome['skipped'].append((show['id'], name, 'not a release day'))
                    continue
                if show['last_run_date'] == today_str:
                    outcome['skipped'].append((show['id'], name, 'already ran today'))
                    continue

            if dry_run:
                preview = preview_show_drip(show)
                result = f"[DRY RUN] '{name}': {preview['detail']}"
                log.info(result)
                outcome['ran'].append((show['id'], name, result))
                continue

            try:
                result = process_show_drip(conn, show, skip_cooldown=skip_cooldown)
                conn.commit()
                log.info(result)
                outcome['ran'].append((show['id'], name, result))
            except Exception as e:
                conn.rollback()
                log.error("Drip failed for '%s': %s", name, e)
                outcome['errors'].append((show['id'], name, str(e)))
                send_notification('failure', f"❌ Drip failed for '{name}': {e}")

        if force_show_id is None and not dry_run:
            set_setting('last_job_run', now_local().isoformat())
            warm_suggestion_caches_async()
            reconcile_sonarr_paths_async(delay=120)
            try:
                run_auto_queue()
            except Exception as e:
                log.error("Auto-queue failed: %s", e)

        # Every run leaves a record, scheduled or manual, so a
        # failed 3am job is visible on the dashboard rather than only in
        # `docker compose logs`. Dry runs are recorded too, marked as such
        # in the detail text, so they don't get confused with a real one.
        detail_parts = []
        if outcome['ran']:
            detail_parts.append(f"{len(outcome['ran'])} {'previewed' if dry_run else 'dripped'}")
        if outcome['errors']:
            detail_parts.append(f"{len(outcome['errors'])} failed")
        detail_text = ", ".join(detail_parts) or "nothing due"
        if dry_run:
            detail_text = f"[DRY RUN] {detail_text}"
        conn.execute(
            f"""INSERT INTO {JOB_RUNS_TABLE}
                (started_at, finished_at, forced_show_id, ran_count, skipped_count, error_count, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (started_at, now_local().isoformat(), force_show_id,
             len(outcome['ran']), len(outcome['skipped']), len(outcome['errors']), detail_text)
        )
        conn.commit()
    finally:
        conn.close()
    if not dry_run:
        sync_discord_schedule_message()
    log.info("Drip job complete.")
    return outcome


def get_last_job_run():
    """Most recent job_runs row, for the dashboard status strip. Returns
    None if the table is empty (fresh install, or before the first run)."""
    with closing(get_db()) as conn:
        row = conn.execute(
            f"SELECT * FROM {JOB_RUNS_TABLE} ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Scheduler setup (guarded against Flask's debug-mode double reload)
# ---------------------------------------------------------------------------
def detect_missed_run():
    """If the container was down over a scheduled run, nothing drips
    and nothing says so; the next 3am run just happens on schedule as if
    yesterday never existed. This computes whether the gap since the last
    recorded run is suspiciously large - more than ~30 hours, giving normal
    single-day slack around the drip hour - and returns a message if so.

    Deliberately computed live rather than stored, so it naturally clears
    itself the moment a run happens (last_job_run updates) rather than
    needing a separate 'dismiss' flag to maintain."""
    last_run_iso = get_setting('last_job_run', '')
    if not last_run_iso:
        return None  # never run yet - nothing to compare against
    try:
        last_run = datetime.fromisoformat(last_run_iso)
    except ValueError:
        return None

    gap = now_local() - last_run
    if gap.total_seconds() < 30 * 3600:
        return None

    days_missed = int(gap.total_seconds() // 86400)
    return (
        f"The last drip check was {days_missed} day(s) ago ({last_run.strftime('%a %b %d, %H:%M')}). "
        f"If the container was down, some releases may have been missed - "
        f"use 'Run drip check now' in Settings to catch up."
    )


def _compress_ranges(nums):
    out, nums = [], sorted(nums)
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ', '.join(out)


def scan_library_health():
    """Looks for trouble in the library without touching it: missing folders,
    gaps in a season's numbering, the same episode in the vault AND Plex or
    twice in one folder, video files with no SxxExx tag, and pool folders
    named like release downloads. Returns [{'show', 'id', 'kind', 'detail'}],
    kind in missing_path / gap / duplicate / unmatched / odd_name."""
    issues = []
    for sh in load_shows():
        if sh['completed_at']:
            continue
        name, sid = sh['show_name'], sh['id']
        vault, plex = sh.get('vault_path') or '', sh.get('plex_path') or ''
        if vault and not os.path.isdir(vault):
            issues.append({'show': name, 'id': sid, 'kind': 'missing_path', 'detail': f"vault folder is missing ({vault})"})
        v_eps = scan_episode_files(vault)
        p_eps = scan_episode_files(plex)
        v_tags = {(e['season'], e['episode']) for e in v_eps}
        p_tags = {(e['season'], e['episode']) for e in p_eps}
        both = sorted(v_tags & p_tags)
        if both:
            issues.append({'show': name, 'id': sid, 'kind': 'duplicate',
                           'detail': f"{len(both)} episode{'s' if len(both) != 1 else ''} in both the vault and Plex (e.g. S{both[0][0]:02d}E{both[0][1]:02d})"})
        for label, eps in (('vault', v_eps), ('Plex', p_eps)):
            seen, dup = set(), set()
            for e in eps:
                if os.path.splitext(e['abs_path'])[1].lower() not in VIDEO_EXTENSIONS:
                    continue
                key = (e['season'], e['episode'])
                if key in seen:
                    dup.add(key)
                seen.add(key)
            if dup:
                d = sorted(dup)[0]
                issues.append({'show': name, 'id': sid, 'kind': 'duplicate',
                               'detail': f"{len(dup)} episode{'s' if len(dup) != 1 else ''} appear twice in {label} (e.g. S{d[0]:02d}E{d[1]:02d})"})
        by_season = {}
        for se, ep in v_tags | p_tags:
            if se > 0:
                by_season.setdefault(se, set()).add(ep)
        for se in sorted(by_season):
            gaps = set(range(1, max(by_season[se]) + 1)) - by_season[se]
            if gaps:
                issues.append({'show': name, 'id': sid, 'kind': 'gap', 'detail': f"season {se} is missing episode {_compress_ranges(gaps)}"})
        unm = find_unmatched_files(vault)
        if unm:
            issues.append({'show': name, 'id': sid, 'kind': 'unmatched',
                           'detail': f"{len(unm)} video file{'s' if len(unm) != 1 else ''} with no episode number ({os.path.basename(unm[0]['rel_path'])})"})
    for folder, _pool in list_pool_folders():
        if _normalize_show_name_for_tvdb_search(folder) != folder:
            issues.append({'show': folder, 'id': None, 'kind': 'odd_name', 'detail': 'pool folder is named like a download'})
    return issues


CATCH_UP_MAX_DROPS = 4          # never release more than this many drops' worth in one catch-up
CATCH_UP_LOOKBACK_DAYS = 14


def build_catch_up_plan(today=None):
    """After downtime: for each show, how many of its release days passed
    without a drip, and so how many episodes it owes. Counts the days after
    the last drip check up to today, but never before a show's own latest
    drip (so a show promoted during the gap isn't double-dripped), and
    skips shows that already ran today. Returns None when there was no gap.
    {'since', 'days', 'items': [{'id', 'name', 'owed_drops', 'episodes', 'detail'}]}"""
    last_iso = get_setting('last_job_run', '')
    if not last_iso:
        return None
    try:
        last = datetime.fromisoformat(last_iso)
    except ValueError:
        return None
    if (now_local() - last).total_seconds() < 30 * 3600:
        return None
    today = today or today_local()
    start = max(last.date() + timedelta(days=1), today - timedelta(days=CATCH_UP_LOOKBACK_DAYS))
    items = []
    with closing(get_db()) as conn:
        latest = {r['show_id']: _date_of(r['at']) for r in conn.execute(
            f"SELECT show_id, MAX(dripped_at) AS at FROM {DRIPPED_TABLE} GROUP BY show_id").fetchall()}
    for sh in load_shows():
        if sh['paused'] or sh['completed_at'] or sh['episodes_remaining'] <= 0:
            continue
        with closing(get_db()) as conn:
            row = conn.execute(f"SELECT last_run_date FROM {TABLE_NAME} WHERE id = ?", (sh['id'],)).fetchone()
        if row and row['last_run_date'] == today.isoformat():
            continue
        first = start
        if latest.get(sh['id']):
            first = max(first, latest[sh['id']] + timedelta(days=1))
        days = parse_release_days(sh['release_days'])
        owed = sum(1 for i in range((today - first).days + 1) if (first + timedelta(days=i)).weekday() in days)
        owed = min(owed, CATCH_UP_MAX_DROPS)
        if owed <= 0:
            continue
        per_drop = max(1, int(sh['episodes_per_drop'] or 1))
        episodes = min(owed * per_drop, sh['episodes_remaining'])
        items.append({'id': sh['id'], 'name': sh['show_name'], 'owed_drops': owed, 'episodes': episodes,
                      'detail': f"{owed} missed drop{'s' if owed != 1 else ''} → {episodes} episode{'s' if episodes != 1 else ''}"})
    return {'since': last.isoformat(), 'days': (today - last.date()).days, 'items': items}


def run_catch_up():
    """Releases what build_catch_up_plan says is owed. Returns [(name, result)]."""
    plan = build_catch_up_plan()
    if not plan:
        return []
    out = []
    conn = get_db()
    try:
        for item in plan['items']:
            row = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (item['id'],)).fetchone()
            if not row:
                continue
            show = dict(row)
            show['episodes_per_drop'] = item['episodes']
            try:
                result = process_show_drip(conn, show)
                conn.commit()
                out.append((item['name'], result))
            except Exception as e:
                conn.rollback()
                log.error("Catch-up failed for '%s': %s", item['name'], e)
                out.append((item['name'], f"failed: {e}"))
        set_setting('last_job_run', now_local().isoformat())
    finally:
        conn.close()
    sync_discord_schedule_message()
    return out


def start_scheduler():
    hour = int(get_setting('drip_hour', '3') or 3)
    minute = int(get_setting('drip_minute', '0') or 0)
    # The scheduler is pinned to the resolved zone rather than the container's
    # clock, and max_instances=1 stops a slow run from overlapping the next.
    scheduler = BackgroundScheduler(timezone=LOCAL_TZ)
    scheduler.add_job(
        run_drip_job, 'cron', hour=hour, minute=minute,
        id=SCHEDULER_JOB_ID, max_instances=1, coalesce=True,
    )
    if get_setting('digest_enabled', '0') == '1':
        dhour = int(get_setting('digest_hour', '8') or 8)
        dminute = int(get_setting('digest_minute', '0') or 0)
        scheduler.add_job(
            run_digest_job, 'cron', hour=dhour, minute=dminute,
            id=DIGEST_JOB_ID, max_instances=1, coalesce=True,
        )

    if get_setting('weekly_digest_enabled', '1') == '1':
        scheduler.add_job(
            run_weekly_digest_job, 'cron', day_of_week='sun', hour=int(get_setting('weekly_digest_hour', '9') or 9), minute=0,
            id=WEEKLY_DIGEST_JOB_ID, max_instances=1, coalesce=True,
        )

    scheduler.start()
    _scheduler_holder['scheduler'] = scheduler
    log.info(
        "Scheduler started - drip check runs daily at %02d:%02d %s.",
        hour, minute, LOCAL_TZ
    )
    return scheduler


def reschedule_drip_job(hour, minute):
    scheduler = _scheduler_holder.get('scheduler')
    if scheduler:
        scheduler.reschedule_job(
            SCHEDULER_JOB_ID, trigger='cron', hour=hour, minute=minute, timezone=LOCAL_TZ
        )


def reschedule_weekly_digest_job(enabled, hour):
    scheduler = _scheduler_holder.get('scheduler')
    if not scheduler:
        return
    existing = scheduler.get_job(WEEKLY_DIGEST_JOB_ID)
    if enabled:
        if existing:
            scheduler.reschedule_job(WEEKLY_DIGEST_JOB_ID, trigger='cron', day_of_week='sun', hour=hour, minute=0, timezone=LOCAL_TZ)
        else:
            scheduler.add_job(run_weekly_digest_job, 'cron', day_of_week='sun', hour=hour, minute=0,
                              id=WEEKLY_DIGEST_JOB_ID, max_instances=1, coalesce=True)
    elif existing:
        scheduler.remove_job(WEEKLY_DIGEST_JOB_ID)


def reschedule_digest_job(enabled, hour, minute):
    """Adds, reschedules or removes the digest job in place, since (unlike
    the drip job) it's optional - most of its life is spent either not
    existing yet or being toggled off again."""
    scheduler = _scheduler_holder.get('scheduler')
    if not scheduler:
        return
    existing = scheduler.get_job(DIGEST_JOB_ID)
    if enabled:
        if existing:
            scheduler.reschedule_job(DIGEST_JOB_ID, trigger='cron', hour=hour, minute=minute, timezone=LOCAL_TZ)
        else:
            scheduler.add_job(
                run_digest_job, 'cron', hour=hour, minute=minute,
                id=DIGEST_JOB_ID, max_instances=1, coalesce=True,
            )
        log.info("Daily digest scheduled at %02d:%02d %s.", hour, minute, LOCAL_TZ)
    elif existing:
        scheduler.remove_job(DIGEST_JOB_ID)
        log.info("Daily digest disabled.")
        log.info("Rescheduled drip job to %02d:%02d %s.", hour, minute, LOCAL_TZ)


def _should_start_background_work():
    """Whether this process owns the scheduler.

    The old guard read `not app.debug`, but app.debug is still False at import
    time (app.run sets it later), so the condition was always true and the
    reloader's parent process started a scheduler of its own alongside the
    child's. Reading the environment directly is the check that actually
    distinguishes the two.

    UNBINGE_TESTING short-circuits the whole block. Importing this module runs
    it, so without that escape hatch merely collecting the test suite would
    start a real scheduler, reconcile real paths, and post to the real Discord
    webhook. Tests call init_db() themselves against a temporary database."""
    if os.environ.get('UNBINGE_TESTING') == '1':
        return False

    debug_mode = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    if not debug_mode:
        return True
    return os.environ.get('WERKZEUG_RUN_MAIN') == 'true'


if _should_start_background_work():
    init_db()
    startup_repairs = reconcile_show_paths()
    if startup_repairs:
        log.info("Startup path reconciliation repaired %d path(s).", len(startup_repairs))
    start_scheduler()
    sync_discord_schedule_message_async()
    warm_suggestion_caches_async(delay=20)


# ---------------------------------------------------------------------------
# Sonarr integration
# Optional: calendar, series lookup, path sync, status report, repoint,
# stop-monitoring and undo. Every call is a no-op when Sonarr is not configured.
# ---------------------------------------------------------------------------

def sonarr_get_calendar(days_ahead=14):
    """Fetches upcoming episode air dates across the user's WHOLE Sonarr
    library (every monitored show, not just ones synced into Unbinge).

    This is a genuinely different thing from Unbinge's own schedule: Unbinge
    projects when files ALREADY ON DISK will drip into Plex on a schedule
    you set; this reports when episodes are actually airing/being released
    according to Sonarr, which may not be downloaded yet at all.

    Returns (events: list[dict], error: str|None). Each event dict has
    'show_name', 'season', 'episode', 'episode_title', 'air_date' (date),
    'air_datetime' (the raw ISO string from Sonarr, or None), 'has_file'.

    Never executed against a live Sonarr instance - written from Sonarr's
    documented v3 API shape, same caveat as sonarr_get_series."""
    base = get_setting('sonarr_url', '').strip().rstrip('/')
    api_key = get_setting('sonarr_api_key', '').strip()
    if not base or not api_key:
        return [], "Sonarr isn't configured - add a URL and API key in Settings to enable this."

    start = today_local()
    end = start + timedelta(days=max(1, days_ahead))

    try:
        resp = requests.get(
            f'{base}/api/v3/calendar',
            params={
                'start': start.isoformat(),
                'end': end.isoformat(),
                'includeSeries': 'true',
            },
            headers={'X-Api-Key': api_key},
            timeout=15,
        )
        resp.raise_for_status()
        raw_episodes = resp.json()
    except requests.RequestException as e:
        log.error("Sonarr calendar fetch failed: %s", e)
        return [], f"Could not reach Sonarr: {e}"
    except ValueError:
        return [], "Sonarr returned an unexpected response - see logs."

    events = []
    for ep in raw_episodes:
        air_dt_str = ep.get('airDateUtc') or ep.get('airDate')
        if not air_dt_str:
            continue
        try:
            # airDateUtc is a full ISO datetime; airDate (fallback) is a bare
            # date. Both parse fine via fromisoformat once 'Z' is normalised.
            air_dt = datetime.fromisoformat(air_dt_str.replace('Z', '+00:00'))
            air_date = air_dt.astimezone(LOCAL_TZ).date() if air_dt.tzinfo else air_dt.date()
        except ValueError:
            continue

        series = ep.get('series') or {}
        events.append({
            'show_name': series.get('title', 'Unknown Show'),
            'season': ep.get('seasonNumber', 0),
            'episode': ep.get('episodeNumber', 0),
            'episode_title': ep.get('title') or '',
            'air_date': air_date,
            'air_datetime': air_dt_str,
            'has_file': bool(ep.get('hasFile')),
        })

    events.sort(key=lambda e: (e['air_date'], e['show_name']))
    return events, None


_SONARR_SERIES_CACHE = {'key': None, 'at': 0.0, 'data': None}


def sonarr_fetch_series(base, api_key, use_cache=True):
    """Whole-library series list from Sonarr. Large libraries on slow hardware
    can take well over 20 seconds to answer, so this waits up to 90 s, and
    reuses the last answer for 60 s so a burst of checks doesn't repeat the
    slow call. Raises requests.RequestException / ValueError."""
    key = (base, api_key)
    c = _SONARR_SERIES_CACHE
    if use_cache and c['key'] == key and c['data'] is not None and time.time() - c['at'] < 60:
        return c['data']
    resp = requests.get(f'{base}/api/v3/series', headers={'X-Api-Key': api_key}, timeout=(10, 90))
    resp.raise_for_status()
    data = resp.json()
    c.update(key=key, at=time.time(), data=data)
    return data


def sonarr_get_series(query_or_tvdb_id):
    """Optional enrichment - looks up a series in the user's own Sonarr
    instance, by TVDB id if given (more reliable) or by title match.
    Returns (details: dict|None, error: str|None). No-ops cleanly with a
    clear message if Sonarr isn't configured, since this is meant to be
    fully optional on top of the TVDB-based flow above.

    Also never executed against a live Sonarr instance - written from
    Sonarr's documented v3 API shape."""
    base = get_setting('sonarr_url', '').strip().rstrip('/')
    api_key = get_setting('sonarr_api_key', '').strip()
    if not base or not api_key:
        return None, "Sonarr isn't configured (optional) - add a URL and API key in Settings to enable it."

    try:
        all_series = sonarr_fetch_series(base, api_key)
    except requests.RequestException as e:
        log.error("Sonarr lookup failed: %s", e)
        return None, f"Could not reach Sonarr: {e}"
    except ValueError:
        return None, "Sonarr returned an unexpected response - see logs."

    match = None
    if isinstance(query_or_tvdb_id, int):
        match = next((s for s in all_series if s.get('tvdbId') == query_or_tvdb_id), None)
    else:
        q = str(query_or_tvdb_id).strip().lower()
        match = next((s for s in all_series if s.get('title', '').strip().lower() == q), None)

    if not match:
        return None, "No matching show found in Sonarr."

    season_counts = {
        s['seasonNumber']: s.get('statistics', {}).get('totalEpisodeCount', 0)
        for s in match.get('seasons', [])
        if s.get('seasonNumber', 0) > 0
    }
    return {
        'sonarr_id': match.get('id'),
        'title': match.get('title'),
        'season_episode_counts': season_counts,
    }, None


def sonarr_target_field(override=None):
    """Which of a show's folders Sonarr should point at while it's dripping:
    'plex_path' (what has been released - Sonarr's count only grows) or
    'vault_path' (what is still waiting)."""
    value = get_setting('sonarr_target', 'plex') if override is None else override
    return 'vault_path' if value == 'vault' else 'plex_path'


def sonarr_track_path(show):
    """The folder Sonarr should currently be pointed at for this show row."""
    return show[sonarr_target_field()]


def sonarr_translate_path(path, mapping=None):
    """Unbinge and Sonarr often see the same folder under different mount
    points (Unbinge at /media/vault, Sonarr at /tv, say). The optional
    sonarr_path_map setting - one 'unbinge_prefix=sonarr_prefix' per line -
    translates a path into Sonarr's view of it, longest matching prefix
    first. With no map, paths pass through unchanged."""
    path = (path or '').rstrip('/')
    pairs = []
    text = get_setting('sonarr_path_map', '') if mapping is None else mapping
    for line in text.splitlines():
        if '=' not in line:
            continue
        ours, theirs = (part.strip().rstrip('/') for part in line.split('=', 1))
        if ours:
            pairs.append((ours, theirs))
    for ours, theirs in sorted(pairs, key=lambda p: -len(p[0])):
        if path == ours or path.startswith(ours + '/'):
            return theirs + path[len(ours):]
    return path


def sonarr_set_series_path(show_name, tvdb_id, old_path, new_path):
    """Points the show's Sonarr series at new_path, WITHOUT moving, renaming
    or re-downloading anything (moveFiles=false: Unbinge has already moved the
    folder itself, Sonarr just needs to know where it went).

    Finds the series by its current path in Sonarr first (the most reliable
    link, since Unbinge is what moved it), then by TVDB id, then by exact
    title - the last two only when they identify exactly one series, so an
    ambiguous match is skipped rather than guessed at.

    Returns (status, detail) with status one of 'updated', 'unchanged',
    'skipped' (not configured / sync off / no unambiguous match) or 'error'.
    Never raises - a Sonarr problem must not interrupt a promote or delete.
    Written from Sonarr's documented v3 API and never run against a live
    instance."""
    base = get_setting('sonarr_url', '').strip().rstrip('/')
    api_key = get_setting('sonarr_api_key', '').strip()
    if not base or not api_key:
        return 'skipped', 'Sonarr is not configured'
    if get_setting('sonarr_sync_paths', '1') != '1':
        return 'skipped', 'Sonarr path sync is switched off'

    old_s, new_s = sonarr_translate_path(old_path), sonarr_translate_path(new_path)
    if old_s == new_s:
        return 'unchanged', 'path is the same from Sonarr\'s point of view'

    headers = {'X-Api-Key': api_key}
    try:
        def norm(p):
            return (p or '').rstrip('/')

        matches, how = [], ''
        # A single-series lookup by TVDB id is quick even when Sonarr takes
        # minutes to list a big library, so it goes first.
        if tvdb_id:
            try:
                quick = requests.get(f"{base}/api/v3/series", params={'tvdbId': tvdb_id}, headers=headers, timeout=(10, 30))
                quick.raise_for_status()
                found = quick.json()
                if isinstance(found, list) and len(found) == 1:
                    matches, how = found, 'TVDB id'
            except (requests.RequestException, ValueError) as e:
                log.info("Quick Sonarr lookup by TVDB id failed for '%s' (%s) - trying the full list.", show_name, e)
        if not matches:
            all_series = sonarr_fetch_series(base, api_key)
            for how, fn in sonarr_match_steps(show_name, tvdb_id, old_s):
                matches = [x for x in all_series if fn(x)]
                if matches:
                    break
        if len(matches) != 1:
            return 'skipped', (
                f"no unambiguous Sonarr series for '{show_name}'" if not matches
                else f"{len(matches)} Sonarr series matched '{show_name}' by {how} - left alone"
            )

        series = matches[0]
        if norm(series.get('path')) == new_s:
            return 'unchanged', 'Sonarr already has this path'

        full = requests.get(f"{base}/api/v3/series/{series['id']}", headers=headers, timeout=15)
        full.raise_for_status()
        body = full.json()
        previous = body.get('path')
        body['path'] = new_s
        put = requests.put(
            f"{base}/api/v3/series/{series['id']}", params={'moveFiles': 'false'},
            headers=headers, json=body, timeout=30,
        )
        put.raise_for_status()
        _SONARR_SERIES_CACHE['data'] = None
        return 'updated', f"Sonarr series path {previous} -> {new_s} (matched by {how}, no files moved)"
    except requests.RequestException as e:
        log.error("Sonarr path sync for '%s' failed: %s", show_name, e)
        return 'error', f"Sonarr path update failed: {e}"
    except (ValueError, KeyError) as e:
        log.error("Sonarr path sync for '%s' got an unexpected response: %s", show_name, e)
        return 'error', "Sonarr returned an unexpected response - see logs"


def _promoted_tvdb_id(show_id):
    try:
        with closing(get_db()) as conn:
            r = conn.execute(f"SELECT tvdb_id FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
        return r['tvdb_id'] if r else None
    except Exception:
        return None


def sync_sonarr_path_async(show_id, show_name, tvdb_id, old_path, new_path):
    """Fire-and-forget Sonarr path update for use inside request handlers and
    the drip job, so a slow Sonarr can't stall them. A successful update or a
    failure is written to history (so you can see Unbinge touched Sonarr);
    'skipped' and 'unchanged' just go to the log."""
    if not old_path or not new_path or old_path == new_path:
        return

    def _run():
        status, detail = sonarr_set_series_path(show_name, tvdb_id, old_path, new_path)
        log.info("Sonarr path sync for '%s': %s - %s", show_name, status, detail)
        if status in ('updated', 'error') or (status == 'skipped' and not any(w in detail for w in ('not configured', 'switched off'))):
            try:
                with closing(get_db()) as conn:
                    log_history(conn, show_id, show_name, 'sonarr' if status == 'updated' else 'failed', detail)
                    conn.commit()
            except Exception as e:
                log.error("Could not record Sonarr sync in history: %s", e)

    threading.Thread(target=_run, daemon=True).start()


def sonarr_health_summary():
    """Read-only Sonarr card for the System page: version, how many shows are
    in sync / differ / not found, and the last path-sync result. Uses the
    cached series list so a visit never triggers a slow 460-series fetch twice.
    Returns None when Sonarr isn't configured."""
    base = get_setting('sonarr_url', '').strip().rstrip('/')
    key = get_setting('sonarr_api_key', '').strip()
    if not base or not key:
        return None
    out = {'error': None, 'version': '', 'series_count': 0,
           'counts': {'ok': 0, 'path-differs': 0, 'ambiguous': 0, 'none': 0}, 'last_sync': None}
    try:
        rep = sonarr_status_report(base, key, use_cache=True)
        out['version'], out['series_count'] = rep['version'], rep['series_count']
        for sh in rep['shows']:
            out['counts'][sh['state']] = out['counts'].get(sh['state'], 0) + 1
    except Exception as e:
        out['error'] = str(e)
    try:
        with closing(get_db()) as conn:
            r = conn.execute(f"SELECT show_name, detail, occurred_at FROM {HISTORY_TABLE} WHERE action='sonarr' ORDER BY occurred_at DESC LIMIT 1").fetchone()
        if r:
            out['last_sync'] = dict(r)
    except Exception:
        pass
    return out


@app.route('/api/sonarr/calendar', methods=['GET'])
def api_sonarr_calendar():
    """Upcoming real air dates from the user's whole Sonarr library, for
    the schedule page's 'Upcoming on Sonarr' panel."""
    try:
        days = int(request.args.get('days', 14))
    except (TypeError, ValueError):
        days = 14
    days = max(1, min(days, 60))

    events, err = sonarr_get_calendar(days_ahead=days)
    if err:
        # Not configured is an expected, quiet state - not an error the UI
        # should alarm about, so it still returns 200 with an empty list
        # plus the message, letting the template decide how to present it.
        return jsonify({"status": "success", "events": [], "message": err})

    return jsonify({
        "status": "success",
        "events": [
            {**e, 'air_date': e['air_date'].isoformat()} for e in events
        ],
        "message": None,
    })


def _loose_title(t):
    """Lower-case, drop a trailing (year) and all punctuation, so
    'Doctor Who (2005)' and 'doctor who' compare equal."""
    t = re.sub(r'\s*\(\d{4}\)\s*$', '', (t or '').strip())
    return re.sub(r'[^a-z0-9]+', '', t.lower())


def sonarr_match_steps(show_name, tvdb_id, path):
    """The ordered ways to find a show's Sonarr series, most reliable first.
    Each step is (label, predicate). Used by both the status report and the
    path sync so they always agree."""
    def norm(p):
        return (p or '').rstrip('/')
    folder = os.path.basename(norm(path)) or show_name
    steps = [('path', lambda x: norm(x.get('path')) == norm(path))]
    if tvdb_id:
        steps.append(('TVDB id', lambda x: x.get('tvdbId') == tvdb_id))
    steps.append(('title', lambda x: (x.get('title') or '').strip().lower() == show_name.strip().lower()))
    steps.append(('folder name', lambda x: os.path.basename(norm(x.get('path'))).lower() == folder.lower()))
    steps.append(('similar title', lambda x: _loose_title(x.get('title')) == _loose_title(show_name)
                  and _loose_title(show_name) != ''))
    return steps


def sonarr_match_series(all_series, show_name, tvdb_id, path):
    """Read-only version of the sync's matching. Returns
    (series|None, how, count_at_the_first_step_that_found_anything)."""
    for how, fn in sonarr_match_steps(show_name, tvdb_id, path):
        found = [x for x in all_series if fn(x)]
        if found:
            return (found[0] if len(found) == 1 else None), how, len(found)
    return None, '', 0


def sonarr_status_report(base, api_key, mapping=None, target=None, use_cache=False, with_checks=False):
    """Live check: Sonarr version plus, per active show, whether Unbinge can
    find its Sonarr series and whether the folder Sonarr has matches ours.
    Raises requests.RequestException / ValueError on connection problems."""
    headers = {'X-Api-Key': api_key}
    st = requests.get(f'{base}/api/v3/system/status', headers=headers, timeout=15)
    st.raise_for_status()
    version = (st.json() or {}).get('version', '?')
    fetch_started = time.monotonic()
    all_series = sonarr_fetch_series(base, api_key, use_cache=use_cache)
    fetch_seconds = time.monotonic() - fetch_started

    conn = get_db()
    try:
        rows = conn.execute(f"SELECT show_name, {sonarr_target_field(target)} AS track_path, tvdb_id FROM {TABLE_NAME} ORDER BY show_name COLLATE NOCASE").fetchall()
        shows = []
        for r in rows:
            tvdb_id = r['tvdb_id']
            ours = sonarr_translate_path(r['track_path'], mapping)
            series, how, n = sonarr_match_series(all_series, r['show_name'], tvdb_id, ours)
            if series:
                in_sync = (series.get('path') or '').rstrip('/') == (ours or '').rstrip('/')
                state = 'ok' if in_sync else 'path-differs'
                detail = f"matched by {how}" + ("" if in_sync else f" - sonarr has {series.get('path')}")
            elif n > 1:
                state, detail = 'ambiguous', f"{n} series match by {how}"
            else:
                state, detail = 'none', 'not found in sonarr'
            shows.append({'name': r['show_name'], 'state': state, 'detail': detail,
                          'ours': ours, 'theirs': (series or {}).get('path', ''),
                          'airing': ((series or {}).get('status') or '').lower() == 'continuing'})
    finally:
        conn.close()
    text = get_setting('sonarr_path_map', '') if mapping is None else mapping
    rules = sum(1 for ln in text.splitlines() if '=' in ln and ln.split('=', 1)[0].strip())
    diag = ''
    try:
        lefts = [ln.split('=', 1)[0].strip().rstrip('/') for ln in text.splitlines() if '=' in ln and ln.split('=', 1)[0].strip()]
        with closing(get_db()) as c2:
            vrows = c2.execute(f"SELECT {sonarr_target_field(target)} AS vault_path FROM {TABLE_NAME} LIMIT 200").fetchall()
        unmatched = [v['vault_path'] for v in vrows
                     if not any(v['vault_path'] == l or v['vault_path'].startswith(l + '/') for l in lefts)]
        if lefts and unmatched:
            vp = unmatched[0]
            best = max(lefts, key=lambda l: len(os.path.commonprefix([l, vp])))
            n = len(os.path.commonprefix([best, vp]))
            diag = (f"{len(unmatched)} of {len(vrows)} vault paths are not covered by any rule. "
                    f"rule {best!r} vs path {vp!r}: they stop matching at character {n + 1} "
                    f"(rule has {best[n:n + 8]!r}, path has {vp[n:n + 8]!r}).")
    except Exception as e:
        log.warning("Sonarr mapping diagnosis failed: %s", e)
    report = {'version': version, 'series_count': len(all_series), 'shows': shows,
              'mapping_rules': rules, 'mapping_diag': diag}
    if with_checks:
        try:
            report['checks'] = sonarr_setup_checks(base, api_key, text, target, shows, fetch_seconds)
        except Exception as e:
            log.warning("Sonarr setup checks failed: %s", e)
            report['checks'] = []
    return report



def _suggest_map_rule(missing_dir, rules):
    """A likely 'ours=theirs' line for a folder no rule covers, by copying how
    a sibling folder (same parent) is mapped. '' when there is nothing to copy."""
    parent = os.path.dirname(missing_dir.rstrip('/'))
    for ours, theirs in rules:
        if os.path.dirname(ours.rstrip('/')) == parent:
            return f"{missing_dir}={os.path.dirname(theirs.rstrip('/'))}/{os.path.basename(missing_dir.rstrip('/'))}"
    return ''


def sonarr_setup_checks(base, api_key, mapping_text, target, shows, fetch_seconds):
    """Settings and paths worth getting right on both ends, each as
    {'label', 'status': ok|warn|info, 'detail'}. Read-only."""
    checks = []
    rules = []
    for line in (mapping_text or '').splitlines():
        if '=' in line:
            ours, theirs = (part.strip().rstrip('/') for part in line.split('=', 1))
            if ours:
                rules.append((ours, theirs))

    # 1. Every folder Unbinge moves shows between has to be one Sonarr can see.
    folders = [('vault', VAULT_DIR), ('plex folder', PLEX_BASE_DIR), ('pool', POOL_DIR)]
    if ANIMATION_POOL_DIR and os.path.normpath(ANIMATION_POOL_DIR) != os.path.normpath(POOL_DIR):
        folders.append(('animation pool', ANIMATION_POOL_DIR))
    for label, folder in folders:
        folder = (folder or '').rstrip('/')
        covered = any(folder == o or folder.startswith(o + '/') for o, _t in rules)
        if covered or not rules:
            continue
        hint = _suggest_map_rule(folder, rules)
        checks.append({'label': f'path mapping: {label}', 'status': 'warn',
                       'detail': f"no rule covers {folder}, so Sonarr would be given a path it can't see."
                                 + (f" Add this line: {hint}" if hint else '')})
    if rules and not any(c['label'].startswith('path mapping') for c in checks):
        checks.append({'label': 'path mapping', 'status': 'ok', 'detail': 'every folder Unbinge uses is covered by a rule'})

    # 2. Where new episodes land.
    airing = [x['name'] for x in shows if x.get('airing')]
    if sonarr_target_field(target) == 'plex_path' and airing:
        checks.append({'label': 'new episodes', 'status': 'warn',
                       'detail': f"{len(airing)} show{'s are' if len(airing) != 1 else ' is'} still airing ({', '.join(airing[:3])}"
                                 f"{'…' if len(airing) > 3 else ''}). With Sonarr pointed at the plex folder, each new episode "
                                 "it downloads lands straight in Plex and skips the drip. Point Sonarr at the vault instead."})
    elif airing:
        checks.append({'label': 'new episodes', 'status': 'ok',
                       'detail': 'Sonarr is pointed at the vault, so new episodes wait there for their turn'})

    # 3. Sonarr's own setting that stops it re-downloading what Unbinge moved out.
    try:
        resp = requests.get(f'{base}/api/v3/config/mediamanagement', headers={'X-Api-Key': api_key}, timeout=15)
        resp.raise_for_status()
        mm = resp.json() or {}
        auto = mm.get('autoUnmonitorPreviouslyDownloadedEpisodes')
        if auto is not None:
            if sonarr_target_field(target) == 'vault_path':
                checks.append({'label': 'sonarr: unmonitor deleted episodes', 'status': 'ok' if auto else 'warn',
                               'detail': 'on - episodes Unbinge moves out of the vault are not downloaded again' if auto else
                               "off - once Unbinge moves an episode out of the vault, Sonarr sees it as missing and downloads it again. "
                               "Turn on Settings > Media Management > Unmonitor Deleted Episodes."})
            else:
                checks.append({'label': 'sonarr: unmonitor deleted episodes', 'status': 'info',
                               'detail': 'on' if auto else 'off (only matters when Sonarr is pointed at the vault)'})
        for key, label, want, why in (('deleteEmptyFolders', 'sonarr: delete empty folders', False,
                                       "on - Sonarr can delete a show's folder when Unbinge has moved everything out of it"),):
            val = mm.get(key)
            if val is not None and bool(val) != want:
                checks.append({'label': label, 'status': 'warn', 'detail': why})
    except (requests.RequestException, ValueError) as e:
        checks.append({'label': 'sonarr: media management', 'status': 'info', 'detail': f"could not read Sonarr's settings ({e})"})

    # 4. A slow Sonarr makes path updates time out, so new episodes go to the old folder.
    if fetch_seconds >= 20:
        checks.append({'label': 'sonarr speed', 'status': 'warn',
                       'detail': f"listing the library took {fetch_seconds:.0f}s. Path updates can time out (Unbinge waits 90s); "
                                 "a nightly check puts any missed ones right."})
    return checks


def sonarr_repoint_plan(base, api_key, mapping=None, target=None):
    """Shows whose Sonarr series is found but points somewhere other than the
    show's vault folder. Returns a list of {name, series_id, from, to}."""
    all_series = sonarr_fetch_series(base, api_key, use_cache=False)
    plan = []
    with closing(get_db()) as conn:
        rows = conn.execute(f"SELECT id, show_name, {sonarr_target_field(target)} AS track_path, tvdb_id FROM {TABLE_NAME} ORDER BY show_name COLLATE NOCASE").fetchall()
    for r in rows:
        want = sonarr_translate_path(r['track_path'], mapping)
        series, how, _n = sonarr_match_series(all_series, r['show_name'], r['tvdb_id'], want)
        if not series:
            continue
        have = (series.get('path') or '')
        if have.rstrip('/') != want.rstrip('/'):
            plan.append({'show_id': r['id'], 'name': r['show_name'], 'series_id': series['id'],
                         'from': have, 'to': want})
    return plan


@app.route('/api/sonarr/repoint', methods=['POST'])
def api_sonarr_repoint():
    """Points Sonarr's series path at each show's vault folder (no files are
    moved - moveFiles=false). Without confirm=1 it only returns what WOULD
    change, so the page can ask first."""
    base = request.form.get('sonarr_url', '').strip().rstrip('/')
    api_key = request.form.get('sonarr_api_key', '').strip()
    if not base or not api_key:
        return jsonify({"status": "error", "message": "Sonarr URL and API key are both required."}), 400
    try:
        plan = sonarr_repoint_plan(base, api_key, request.form.get('sonarr_path_map'), request.form.get('sonarr_target'))
    except requests.RequestException as e:
        return jsonify({"status": "error", "message": f"Could not reach Sonarr: {e}"}), 502
    except ValueError:
        return jsonify({"status": "error", "message": "Sonarr returned an unexpected response."}), 502
    if request.form.get('confirm') != '1':
        return jsonify({"status": "success", "plan": plan})

    headers = {'X-Api-Key': api_key}
    done, failed = 0, []
    for item in plan:
        try:
            full = requests.get(f"{base}/api/v3/series/{item['series_id']}", headers=headers, timeout=30)
            full.raise_for_status()
            body = full.json()
            body['path'] = item['to']
            put = requests.put(f"{base}/api/v3/series/{item['series_id']}", params={'moveFiles': 'false'},
                               headers=headers, json=body, timeout=60)
            put.raise_for_status()
            with closing(get_db()) as conn:
                log_history(conn, item['show_id'], item['name'], 'sonarr',
                            f"Sonarr series path {item['from']} -> {item['to']} (repointed to {'Plex folder' if sonarr_target_field()=='plex_path' else 'vault'}, no files moved)")
                conn.commit()
            done += 1
        except (requests.RequestException, ValueError) as e:
            log.error("Sonarr repoint of '%s' failed: %s", item['name'], e)
            failed.append(item['name'])
    _SONARR_SERIES_CACHE['data'] = None
    msg = f"Repointed {done} show{'s' if done != 1 else ''} in Sonarr."
    if failed:
        return jsonify({"status": "error", "message": msg + " Failed: " + ", ".join(failed[:5])}), 502
    return jsonify({"status": "success", "message": msg, "done": done})


def sonarr_apply_path(base, api_key, series_id, new_path):
    """Sets a Sonarr series' folder without moving anything. Raises
    requests.RequestException / ValueError. Returns the path it replaced."""
    headers = {'X-Api-Key': api_key}
    full = requests.get(f"{base}/api/v3/series/{series_id}", headers=headers, timeout=30)
    full.raise_for_status()
    body = full.json()
    previous = body.get('path')
    body['path'] = new_path
    put = requests.put(f"{base}/api/v3/series/{series_id}", params={'moveFiles': 'false'},
                       headers=headers, json=body, timeout=(10, 120))
    put.raise_for_status()
    return previous


def reconcile_sonarr_paths():
    """Puts right any show whose Sonarr folder differs from where Unbinge
    keeps it (a path update that timed out or failed earlier, a show Sonarr
    was re-pointed on by hand). Runs nightly after the drip and shortly after
    start-up; does nothing unless Sonarr is set up with path sync on.
    Returns the number of shows it fixed."""
    base = get_setting('sonarr_url', '').strip().rstrip('/')
    key = get_setting('sonarr_api_key', '').strip()
    if not base or not key or get_setting('sonarr_sync_paths', '1') != '1':
        return 0
    fixed = 0
    try:
        plan = sonarr_repoint_plan(base, key)
    except (requests.RequestException, ValueError) as e:
        log.warning("Sonarr path check skipped - could not read Sonarr: %s", e)
        return 0
    for item in plan:
        try:
            previous = sonarr_apply_path(base, key, item['series_id'], item['to'])
            with closing(get_db()) as conn:
                log_history(conn, item['show_id'], item['name'], 'sonarr',
                            f"Sonarr series path {previous} -> {item['to']} (put right by the nightly path check, no files moved)")
                conn.commit()
            fixed += 1
        except (requests.RequestException, ValueError) as e:
            log.warning("Could not put Sonarr's path right for '%s': %s", item['name'], e)
    if fixed:
        _SONARR_SERIES_CACHE['data'] = None
        log.info("Sonarr path check fixed %d show(s).", fixed)
    return fixed


def reconcile_sonarr_paths_async(delay=0):
    if not BACKGROUND_WARMING:
        return

    def run():
        if delay:
            time.sleep(delay)
        try:
            reconcile_sonarr_paths()
        except Exception as e:
            log.warning("Sonarr path check failed: %s", e)
    threading.Thread(target=run, name='sonarr-path-check', daemon=True).start()


def _sonarr_creds_from_form():
    base = request.form.get('sonarr_url', '').strip().rstrip('/')
    api_key = request.form.get('sonarr_api_key', '').strip()
    return base, api_key


def sonarr_unmonitor_plan(base, api_key, mapping=None, target=None):
    """Episodes Sonarr is still monitoring that Unbinge is holding back.

    While a show drips, Sonarr watches the Plex folder, which only holds the
    episodes released so far - so everything still waiting in the vault looks
    'missing' and would be searched for and downloaded, defeating the drip.
    Returns [{name, show_id, series_id, episode_ids, count}] for the shows
    where such episodes exist. Read-only."""
    headers = {'X-Api-Key': api_key}
    all_series = sonarr_fetch_series(base, api_key, use_cache=False)
    plan = []
    with closing(get_db()) as conn:
        rows = conn.execute(
            f"SELECT id, show_name, vault_path, tvdb_id, {sonarr_target_field(target)} AS track_path "
            f"FROM {TABLE_NAME} WHERE completed_at IS NULL ORDER BY show_name COLLATE NOCASE"
        ).fetchall()
        for r in rows:
            series, _how, _n = sonarr_match_series(
                all_series, r['show_name'], r['tvdb_id'], sonarr_translate_path(r['track_path'], mapping))
            if not series:
                continue
            waiting = {(e['season'], e['episode']) for e in remaining_episode_files(
                r['vault_path'], get_dripped_set(conn, r['id']), get_excluded_set(conn, r['id']))}
            if not waiting:
                continue
            resp = requests.get(f"{base}/api/v3/episode", params={'seriesId': series['id']},
                                headers=headers, timeout=(10, 60))
            resp.raise_for_status()
            ids = [ep['id'] for ep in resp.json()
                   if ep.get('monitored') and (ep.get('seasonNumber'), ep.get('episodeNumber')) in waiting]
            if ids:
                plan.append({'name': r['show_name'], 'show_id': r['id'], 'series_id': series['id'],
                             'episode_ids': ids, 'count': len(ids)})
    return plan


@app.route('/api/sonarr/unmonitor', methods=['POST'])
def api_sonarr_unmonitor():
    """Stops Sonarr monitoring episodes still waiting in the vault. Without
    confirm=1 it only reports what it would change."""
    base, api_key = _sonarr_creds_from_form()
    if not base or not api_key:
        return jsonify({"status": "error", "message": "Sonarr URL and API key are both required."}), 400
    try:
        plan = sonarr_unmonitor_plan(base, api_key, request.form.get('sonarr_path_map'), request.form.get('sonarr_target'))
    except requests.RequestException as e:
        return jsonify({"status": "error", "message": f"Could not reach Sonarr: {e}"}), 502
    except ValueError:
        return jsonify({"status": "error", "message": "Sonarr returned an unexpected response."}), 502
    if request.form.get('confirm') != '1':
        return jsonify({"status": "success", "plan": [{k: v for k, v in p.items() if k != 'episode_ids'} for p in plan]})

    headers = {'X-Api-Key': api_key}
    shows_done, eps_done, failed = 0, 0, []
    for item in plan:
        try:
            put = requests.put(f"{base}/api/v3/episode/monitor", headers=headers, timeout=60,
                               json={'episodeIds': item['episode_ids'], 'monitored': False})
            put.raise_for_status()
            with closing(get_db()) as conn:
                log_history(conn, item['show_id'], item['name'], 'sonarr',
                            f"Stopped monitoring {item['count']} episode(s) in Sonarr that are still waiting in the vault")
                conn.commit()
            shows_done += 1
            eps_done += item['count']
        except requests.RequestException as e:
            log.error("Sonarr unmonitor for '%s' failed: %s", item['name'], e)
            failed.append(item['name'])
    msg = f"Stopped monitoring {eps_done} episode{'s' if eps_done != 1 else ''} across {shows_done} show{'s' if shows_done != 1 else ''}."
    if failed:
        return jsonify({"status": "error", "message": msg + " Failed: " + ", ".join(failed[:5])}), 502
    return jsonify({"status": "success", "message": msg, "done": eps_done})


_PATH_CHANGE_RE = re.compile(r'^Sonarr series path (.+?) -> (.+?) \(')


def last_sonarr_path_change():
    """The most recent 'sonarr' history row that records a path change and has
    not itself been undone. Returns {history_id, show_id, show_name, tvdb_id,
    from, to} or None. An undo is logged as 'Undid: ...', which ends the
    chain, so undo can't be pressed twice in a row."""
    with closing(get_db()) as conn:
        row = conn.execute(
            f"SELECT id, show_id, show_name, detail FROM {HISTORY_TABLE} WHERE action = 'sonarr' "
            f"AND (detail LIKE 'Sonarr series path %' OR detail LIKE 'Undid:%') ORDER BY occurred_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if not row or row['detail'].startswith('Undid:'):
            return None
        m = _PATH_CHANGE_RE.match(row['detail'])
        if not m:
            return None
        show = conn.execute(f"SELECT tvdb_id FROM {TABLE_NAME} WHERE id = ?", (row['show_id'],)).fetchone()
    return {'history_id': row['id'], 'show_id': row['show_id'], 'show_name': row['show_name'],
            'tvdb_id': show['tvdb_id'] if show else None, 'from': m.group(1), 'to': m.group(2)}


@app.route('/api/sonarr/undo-path', methods=['POST'])
def api_sonarr_undo_path():
    """Puts Sonarr's series path back to what it was before the last change
    Unbinge made. Without confirm=1 it only says what it would do."""
    base, api_key = _sonarr_creds_from_form()
    if not base or not api_key:
        return jsonify({"status": "error", "message": "Sonarr URL and API key are both required."}), 400
    change = last_sonarr_path_change()
    if not change:
        return jsonify({"status": "success", "plan": []})
    if request.form.get('confirm') != '1':
        return jsonify({"status": "success", "plan": [change]})
    headers = {'X-Api-Key': api_key}
    try:
        all_series = sonarr_fetch_series(base, api_key, use_cache=False)
        matches = []
        for _how, fn in sonarr_match_steps(change['show_name'], change['tvdb_id'], change['to']):
            matches = [x for x in all_series if fn(x)]
            if matches:
                break
        if len(matches) != 1:
            return jsonify({"status": "error", "message": "Couldn't find exactly one Sonarr series for that show - nothing changed."}), 409
        sid = matches[0]['id']
        full = requests.get(f"{base}/api/v3/series/{sid}", headers=headers, timeout=30)
        full.raise_for_status()
        body = full.json()
        body['path'] = change['from']
        put = requests.put(f"{base}/api/v3/series/{sid}", params={'moveFiles': 'false'},
                           headers=headers, json=body, timeout=60)
        put.raise_for_status()
    except (requests.RequestException, ValueError) as e:
        return jsonify({"status": "error", "message": f"Sonarr undo failed: {e}"}), 502
    _SONARR_SERIES_CACHE['data'] = None
    with closing(get_db()) as conn:
        log_history(conn, change['show_id'], change['show_name'], 'sonarr',
                    f"Undid: Sonarr series path put back to {change['from']} (no files moved)")
        conn.commit()
    return jsonify({"status": "success", "message": f"Put '{change['show_name']}' back to {change['from']} in Sonarr."})


@app.route('/api/test-sonarr', methods=['POST'])
def api_test_sonarr():
    """Settings page 'Test Connection' button for the optional Sonarr link.
    Uses the current form values; on success also returns a per-show report
    so you can see whether path sync will find each show."""
    base = request.form.get('sonarr_url', '').strip().rstrip('/')
    api_key = request.form.get('sonarr_api_key', '').strip()
    log.info("Testing Sonarr connection (url provided: %s, key provided: %s)...", bool(base), bool(api_key))
    if not base or not api_key:
        return jsonify({"status": "error", "message": "Sonarr URL and API key are both required."}), 400
    try:
        report = sonarr_status_report(base, api_key, request.form.get('sonarr_path_map'), request.form.get('sonarr_target'), with_checks=True)
    except requests.RequestException as e:
        log.warning("Sonarr test connection failed: %s", e)
        return jsonify({"status": "error", "message": f"Could not reach Sonarr: {e}"}), 502
    except ValueError:
        return jsonify({"status": "error", "message": "Sonarr returned an unexpected response."}), 502
    problems = sum(1 for x in report['shows'] if x['state'] != 'ok')
    log.info("Sonarr test connection succeeded (v%s).", report['version'])
    return jsonify({
        "status": "success",
        "message": f"Sonarr v{report['version']} OK - {report['series_count']} series.",
        "report": report, "problems": problems,
    })


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route('/')
def index():
    sort = request.args.get('sort', 'day')
    if sort not in ('day', 'name', 'status'):
        sort = 'day'
    shows = load_shows(sort=sort)

    # Reuses the same projection built for the Discord schedule message -
    # one lookup, keyed by show name, so the dashboard can show "what's
    # dripping next and when" without duplicating the scheduling logic.
    # Passing `shows` (already loaded above) skips a second load_shows()
    # pass inside build_next_up_events/project_schedule, which would
    # otherwise re-run a DB query and a vault directory walk per show on
    # every single dashboard load.
    next_up_map = {ev['show_name']: ev for ev in build_next_up_events(shows=shows)}

    counts = {
        'active': sum(1 for s in shows if not s['paused'] and not s['completed_at']),
        'cooldown': sum(1 for s in shows if not s['paused'] and s['completed_at']),
        'paused': sum(1 for s in shows if s['paused']),
    }

    # "Next drip check in 8h 14m" on the dashboard itself. Settings
    # already showed the next run time, but that's not where anyone actually
    # looks first.
    scheduler = _scheduler_holder.get('scheduler')
    job = scheduler.get_job(SCHEDULER_JOB_ID) if scheduler else None
    next_run_iso = job.next_run_time.isoformat() if job and job.next_run_time else None

    last_run = get_last_job_run()
    undoable = get_undoable_drip()
    missed_run_notice = detect_missed_run()

    all_tags = sorted({t for s in shows for t in s['tags']}, key=str.lower)

    return render_template(
        'index.html', shows=shows, current_sort=sort,
        next_up_map=next_up_map, counts=counts, next_run_iso=next_run_iso,
        last_run=last_run, undoable=undoable, missed_run_notice=missed_run_notice, catch_up=(build_catch_up_plan() if missed_run_notice else None), ending_notice=up_next_attention(shows=shows),
        all_tags=all_tags,
    )


@app.route('/calendar.ics', methods=['GET'])
def serve_calendar_ics():
    """The subscribable calendar feed. Google Calendar (Settings -> Add
    calendar -> From URL) polls this periodically rather than accepting a
    one-time file upload, so this needs to be a live endpoint that always
    reflects the current schedule, not a static generated file.

    Deliberately exempt from auth (see AUTH_EXEMPT_PATHS) even when a
    password is configured - Google Calendar can't send custom headers or a
    password with a subscription URL, so this has to stay reachable without
    one. Anyone who has this exact URL can see your drip schedule and (if
    configured) your Sonarr library's air dates. Not sensitive information,
    but worth knowing before sharing the URL.

    This ALSO means Google's own servers need to be able to reach this URL
    over the public internet - a localhost or LAN-only address works fine
    when you open it yourself, but Google's fetcher has no way to reach
    it, which silently looks identical to "hasn't refreshed yet." If
    Unbinge isn't reachable from outside your network, use
    /calendar-download instead for a one-off file you import by hand."""
    try:
        ics_text = build_ical_feed()
    except Exception as e:
        log.error("Calendar feed generation failed: %s", e)
        return "Calendar generation failed - check the container logs.", 500

    return ics_text, 200, {
        'Content-Type': 'text/calendar; charset=utf-8',
        'Content-Disposition': 'inline; filename="unbinge-schedule.ics"',
    }


@app.route('/calendar-download', methods=['GET'])
def download_calendar_ics():
    """A one-off downloadable .ics file, for importing by hand into Google
    Calendar (Settings -> Import & export -> Import) rather than
    subscribing to a live URL. This is the answer for anyone whose Unbinge
    isn't reachable from the public internet, since Google's import feature
    accepts an uploaded file directly and never needs to fetch anything
    itself.

    Unlike /calendar.ics, this is NOT exempt from auth - a manual download
    is a real logged-in user clicking a button, not an external service
    that has no way to authenticate, so there's no reason to weaken the
    same protection every other page gets. The content is otherwise
    identical; only the response headers differ (a forced download with a
    dated filename, instead of the inline rendering a live subscription
    expects).

    This is a static snapshot, not a live sync - re-download and re-import
    whenever the schedule changes meaningfully (the settings page suggests
    monthly, which comfortably covers most shows' release cadence)."""
    try:
        ics_text = build_ical_feed()
    except Exception as e:
        log.error("Calendar file generation failed: %s", e)
        return "Calendar generation failed - check the container logs.", 500

    filename = f"unbinge-schedule-{today_local().isoformat()}.ics"
    return ics_text, 200, {
        'Content-Type': 'text/calendar; charset=utf-8',
        'Content-Disposition': f'attachment; filename="{filename}"',
    }


@app.route('/posters/<path:filename>')
def serve_poster(filename):
    """Serves locally-cached poster images (see cache_poster_locally).
    Uses send_from_directory rather than a manual open(), which handles
    path traversal safety, correct content-type, and caching headers."""
    return send_from_directory(POSTERS_DIR, filename, max_age=86400 * 30)


def gather_system_checks():
    """Consolidates every health-relevant signal that already exists
    somewhere in Unbinge - database, scheduler, disk space, TVDB, Sonarr,
    path drift - into one list, instead of them being scattered across
    separate banners and endpoints with no single place to look. Each item
    is {'label', 'status': 'ok'|'warn'|'error', 'detail'}."""
    checks = []

    try:
        with closing(get_db()) as conn:
            conn.execute(f"SELECT 1 FROM {TABLE_NAME} LIMIT 1;").fetchone()
        checks.append({'label': 'Database', 'status': 'ok', 'detail': DB_FILE})
    except Exception as e:
        checks.append({'label': 'Database', 'status': 'error', 'detail': str(e)})

    scheduler = _scheduler_holder.get('scheduler')
    job = scheduler.get_job(SCHEDULER_JOB_ID) if scheduler else None
    if scheduler and scheduler.running and job:
        next_run = job.next_run_time.strftime('%Y-%m-%d %H:%M %Z') if job.next_run_time else 'unknown'
        checks.append({'label': 'Scheduler', 'status': 'ok', 'detail': f'next run {next_run}'})
    else:
        checks.append({'label': 'Scheduler', 'status': 'error', 'detail': 'not running'})

    try:
        free = shutil.disk_usage(VAULT_DIR).free
        status = 'ok' if free > 5 * 1024**3 else ('warn' if free > 1024**3 else 'error')
        checks.append({'label': 'Vault disk space', 'status': status, 'detail': f'{format_bytes_human(free)} free'})
    except OSError as e:
        checks.append({'label': 'Vault disk space', 'status': 'warn', 'detail': f'could not check: {e}'})

    tvdb_key = get_setting('tvdb_api_key', '').strip()
    if tvdb_key:
        token, err = tvdb_get_token()
        checks.append({'label': 'TVDB', 'status': 'ok' if token else 'error',
                        'detail': 'connected' if token else (err or 'connection failed')})
    else:
        checks.append({'label': 'TVDB', 'status': 'warn', 'detail': 'not configured - posters disabled'})

    sonarr_url = get_setting('sonarr_url', '').strip()
    if sonarr_url:
        _events, err = sonarr_get_calendar(days_ahead=1)
        checks.append({'label': 'Sonarr', 'status': 'ok' if not err else 'error', 'detail': err or 'connected'})
    else:
        checks.append({'label': 'Sonarr', 'status': 'warn', 'detail': 'not configured (optional)'})

    last_run = get_last_job_run()
    if last_run and last_run['error_count'] > 0:
        checks.append({'label': 'Last drip run', 'status': 'error',
                        'detail': f"{last_run['error_count']} show(s) failed - see History"})
    elif last_run:
        checks.append({'label': 'Last drip run', 'status': 'ok', 'detail': last_run['detail']})
    else:
        checks.append({'label': 'Last drip run', 'status': 'warn', 'detail': 'never run yet'})

    missed = detect_missed_run()
    if missed:
        checks.append({'label': 'Run schedule', 'status': 'warn', 'detail': missed})

    try:
        ending = shows_ending_without_successor()
    except Exception as e:
        log.warning("Could not check for shows ending without a successor: %s", e)
        ending = []
    if ending:
        names = ', '.join(x['name'] for x in ending[:3]) + (f" +{len(ending) - 3} more" if len(ending) > 3 else '')
        checks.append({'label': 'Up next', 'status': 'warn', 'detail': f"nothing queued after: {names}"})

    return checks


def build_next_run_plan():
    """What the next scheduled run will do, without touching anything: the
    date/time it fires and, for each show due on that weekday, the same
    answer the Preview button gives. Mirrors run_drip_job's own gating
    (paused, release day, already ran that day)."""
    now = now_local()
    try:
        hour = int(get_setting('drip_hour', '3') or 3)
        minute = int(get_setting('drip_minute', '0') or 0)
    except ValueError:
        hour, minute = 3, 0
    run_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if run_at <= now:
        run_at += timedelta(days=1)
    weekday, run_date = run_at.weekday(), run_at.date().isoformat()

    items, idle = [], 0
    with closing(get_db()) as conn:
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM {TABLE_NAME} ORDER BY show_name COLLATE NOCASE").fetchall()]
        for show in rows:
            if show.get('paused'):
                idle += 1
                continue
            days = parse_release_days(show.get('release_days') or show.get('release_day'))
            if weekday not in days or show.get('last_run_date') == run_date:
                idle += 1
                continue
            try:
                pv = preview_show_drip(show, conn)
            except Exception as e:
                pv = {'action': 'error', 'detail': str(e)}
            items.append({'id': show['id'], 'name': show['show_name'], 'action': pv['action'],
                          'detail': pv['detail'], 'files': pv.get('files', [])})
    return {'run_at': run_at.strftime('%a %d %b %H:%M'), 'items': items, 'idle': idle,
            'dry_run': get_setting('dry_run', '0') == '1'}


@app.route('/api/weekly-digest/send', methods=['POST'])
def api_weekly_digest_send():
    """Settings button: build the weekly digest now and send it (or, with no
    webhook set, just show it)."""
    message = build_weekly_digest()
    if message is None:
        return jsonify({"status": "success", "message": "Nothing to report yet this week.", "text": ""})
    sent = bool(get_setting('webhook_url', '').strip())
    if sent:
        send_notification('digest', message)
    return jsonify({"status": "success", "text": message,
                    "message": "Weekly digest sent." if sent else "No webhook is set, so here is what it would say."})


@app.route('/api/pool-marks', methods=['POST'])
def api_pool_marks():
    """Bulk label pool folders. JSON: {names: [...], mark: 'shortlist'|'rewatchable'|'animation', value: bool}"""
    data = request.get_json(silent=True) or {}
    names, mark = data.get('names') or [], data.get('mark')
    if mark not in POOL_MARK_FIELDS or not isinstance(names, list) or not names:
        return jsonify({"status": "error", "message": "Pick at least one show and a valid label."}), 400
    with closing(get_db()) as conn:
        set_pool_marks(conn, [str(n) for n in names][:500], mark, bool(data.get('value', True)))
    return jsonify({"status": "success", "message": f"Updated {len(names)} show{'s' if len(names) != 1 else ''}."})


@app.route('/api/library-health', methods=['GET'])
def api_library_health():
    issues = scan_library_health()
    return jsonify({"status": "success", "count": len(issues), "issues": issues})


@app.route('/api/catch-up', methods=['GET', 'POST'])
def api_catch_up():
    """GET: what a catch-up after downtime would release. POST: do it."""
    if request.method == 'GET':
        return jsonify({"status": "success", "plan": build_catch_up_plan()})
    if get_setting('dry_run', '0') == '1':
        return jsonify({"status": "error", "message": "Dry-run mode is on, so nothing will be released."}), 400
    results = run_catch_up()
    failed = [r for r in results if r[1].startswith('failed')]
    return jsonify({"status": "error" if failed and len(failed) == len(results) else "success",
                    "message": f"Caught up {len(results) - len(failed)} show(s)" + (f", {len(failed)} failed" if failed else '') + '.'})


@app.route('/api/next-run', methods=['GET'])
def api_next_run():
    return jsonify(build_next_run_plan())


@app.route('/system')
def system_page():
    checks = gather_system_checks()
    overall = 'error' if any(c['status'] == 'error' for c in checks) else \
              ('warn' if any(c['status'] == 'warn' for c in checks) else 'ok')
    return render_template('system.html', checks=checks, overall=overall, app_version=APP_VERSION,
                           sonarr=sonarr_health_summary(), next_run=build_next_run_plan())


# gather_system_checks() makes a live Sonarr request (and a TVDB token
# check) every time it runs. The sidebar health dot on EVERY page polls
# /api/system-status every 60s from every open browser tab, so without
# this cache, two tabs open is two live Sonarr calls a minute indefinitely
# - a background cost that scales with how long the app sits open, not
# with anything the user is actually doing. A ~45s TTL means at most one
# real check per polling interval, shared across tabs, while staying
# close enough to real-time for a status dot. The full /system page (an
# explicit visit, not a background poll) always computes fresh.
_SYSTEM_STATUS_CACHE_TTL_SECONDS = 45
_system_status_cache = {'at': None, 'data': None}


@app.route('/api/system-status', methods=['GET'])
def api_system_status():
    """Lightweight version of the same checks, for the sidebar's health dot -
    polled periodically without needing the full page. Cached briefly (see
    _SYSTEM_STATUS_CACHE_TTL_SECONDS) since this is a background poll, not
    a user-initiated check."""
    cached_at = _system_status_cache['at']
    if cached_at and (time.monotonic() - cached_at) < _SYSTEM_STATUS_CACHE_TTL_SECONDS:
        return jsonify(_system_status_cache['data'])

    checks = gather_system_checks()
    overall = 'error' if any(c['status'] == 'error' for c in checks) else \
              ('warn' if any(c['status'] == 'warn' for c in checks) else 'ok')
    payload = {'overall': overall, 'checks': checks}
    _system_status_cache['at'] = time.monotonic()
    _system_status_cache['data'] = payload
    return jsonify(payload)


@app.route('/health', methods=['GET'])
def health():
    """Liveness probe for the container healthcheck. Reports on the two things
    that can be broken while the process is still technically running: the
    database being unreachable, and the scheduler having died. Returns 503 in
    either case so Docker marks the container unhealthy rather than leaving a
    zombie that serves pages but never drips anything."""
    checks = {'database': False, 'scheduler': False}

    try:
        with closing(get_db()) as conn:
            conn.execute(f"SELECT 1 FROM {TABLE_NAME} LIMIT 1;").fetchone()
        checks['database'] = True
    except Exception as e:
        log.warning("Health check: database unreachable: %s", e)

    scheduler = _scheduler_holder.get('scheduler')
    job = scheduler.get_job(SCHEDULER_JOB_ID) if scheduler else None
    checks['scheduler'] = bool(scheduler and scheduler.running and job)

    healthy = all(checks.values())
    payload = {
        'status': 'ok' if healthy else 'degraded',
        'version': APP_VERSION,
        'timezone': str(LOCAL_TZ),
        'local_time': now_local().isoformat(timespec='seconds'),
        'checks': checks,
    }
    if job and job.next_run_time:
        payload['next_run'] = job.next_run_time.isoformat()

    return jsonify(payload), (200 if healthy else 503)


@app.route('/pool')
def pool_page():
    """Everything in POOL_DIR, not just the shows currently being dripped -
    the promote modal's search only shows up once you already know the name
    you're looking for. This is the browse-first view: what's actually in
    the library, what's already active, and a one-click way to start
    dripping one of the rest."""
    query = request.args.get('q', '').strip()
    query_lower = query.lower()

    shows = load_shows()
    active_names = {s['show_name'] for s in shows}
    poster_by_show = {s['show_name']: s.get('poster_url') for s in shows}

    entries = []
    f_genre = request.args.get('genre', '').strip().lower()
    f_status = request.args.get('status', '').strip().lower()      # ended | continuing
    f_length = request.args.get('length', '').strip().lower()      # short | medium | long
    f_mark = request.args.get('mark', '').strip().lower()          # shortlist | rewatchable | animation
    f_watched = request.args.get('watched', '').strip().lower()    # yes | no
    pool_exists = any(os.path.exists(d) for d in pool_dirs())
    all_genres = set()
    if pool_exists:
        names = list_pool_folders()

        # Already-added shows already have a poster cached on the show
        # record - free. A not-yet-added folder needs a TVDB lookup, which
        # is cached after the first call but costs a network round-trip on
        # a cold cache, so (like the genre recommendations above) that's
        # capped per request rather than run against the whole pool at once.
        prefetch_video_counts([os.path.join(pool, name) for name, pool in names])
        scanned = 0
        with closing(get_db()) as conn:
            marks = get_pool_marks(conn)
            finished = {r['show_name'].lower() for r in conn.execute(
                f"SELECT DISTINCT show_name FROM {HISTORY_TABLE} WHERE action = 'graduated'").fetchall()}
            for name, pool in names:
                if query_lower and query_lower not in name.lower():
                    continue
                facts = pool_folder_cached_facts(conn, name)
                all_genres.update(facts['genres'])
                mk = marks.get(name.lower(), {})
                n_eps = count_video_files(os.path.join(pool, name))
                if f_genre and f_genre not in facts['genres']:
                    continue
                if f_status and facts['status'] != f_status:
                    continue
                if f_length and not ((f_length == 'short' and n_eps <= 20) or (f_length == 'medium' and 20 < n_eps <= 60) or (f_length == 'long' and n_eps > 60)):
                    continue
                if f_mark and not mk.get(f_mark):
                    continue
                if f_watched and (name.lower() in finished) != (f_watched == 'yes'):
                    continue
                already_added = name in active_names
                if already_added:
                    poster_url = poster_by_show.get(name) or ''
                elif scanned < POOL_RECOMMENDATION_SCAN_CAP:
                    poster_url = get_pool_folder_poster(conn, name)
                    scanned += 1
                else:
                    poster_url = ''
                entries.append({
                    'name': name,
                    'episode_count': n_eps,
                    'marks': mk,
                    'status': facts['status'],
                    'already_added': already_added,
                    'poster_url': poster_url,
                    'pool': 'animation' if (ANIMATION_POOL_DIR and pool == pool_dirs()[-1] and len(pool_dirs()) > 1) else '',
                })

    return render_template(
        'pool.html', entries=entries, query=query, all_genres=sorted(all_genres),
        filters={'genre': f_genre, 'status': f_status, 'length': f_length, 'mark': f_mark, 'watched': f_watched},
        pool_exists=pool_exists, pool_dir=' + '.join(pool_dirs()),
    )


STATS_WEEKDAY_LABELS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat']


@app.route('/stats')
def stats_page():
    """A quiet library this size doesn't need a dashboard full of charts,
    just the handful of numbers someone would actually want to know:
    how much has shipped, whether it's still shipping, and when it
    tends to land. Everything here reads from dripped_episodes (one row
    per episode) rather than drip_history (one row per batch), since the
    former is the authoritative per-episode record."""
    shows = load_shows()
    show_counts = {
        'active': sum(1 for s in shows if not s['paused'] and not s['completed_at']),
        'cooldown': sum(1 for s in shows if not s['paused'] and s['completed_at']),
        'paused': sum(1 for s in shows if s['paused']),
    }
    total_shows = len(shows)

    since_30d = (now_local() - timedelta(days=30)).isoformat()

    with closing(get_db()) as conn:
        total_episodes = conn.execute(
            f"SELECT COUNT(*) AS c FROM {DRIPPED_TABLE}"
        ).fetchone()['c']

        activity_rows = conn.execute(
            f"SELECT date(dripped_at) AS d, COUNT(*) AS c FROM {DRIPPED_TABLE} "
            f"WHERE dripped_at >= ? GROUP BY d ORDER BY d ASC",
            (since_30d,),
        ).fetchall()

        weekday_rows = conn.execute(
            f"SELECT strftime('%w', dripped_at) AS wd, COUNT(*) AS c "
            f"FROM {DRIPPED_TABLE} GROUP BY wd"
        ).fetchall()

        top_shows = conn.execute(f"""
            SELECT s.show_name AS show_name, COUNT(*) AS c
            FROM {DRIPPED_TABLE} d
            JOIN {TABLE_NAME} s ON s.id = d.show_id
            GROUP BY d.show_id
            ORDER BY c DESC
            LIMIT 5
        """).fetchall()

        failure_count = conn.execute(
            f"SELECT COUNT(*) AS c FROM {HISTORY_TABLE} WHERE action = 'failed'"
        ).fetchone()['c']

        first_drip = conn.execute(
            f"SELECT MIN(dripped_at) AS m FROM {DRIPPED_TABLE}"
        ).fetchone()['m']

    # Day-by-day series for the last 30 days, zero-filled so the chart
    # doesn't silently skip quiet days.
    activity_by_date = {r['d']: r['c'] for r in activity_rows}
    today = today_local()
    activity_series = []
    for i in range(29, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        activity_series.append({'date': d, 'count': activity_by_date.get(d, 0)})
    max_activity = max((p['count'] for p in activity_series), default=0)

    weekday_counts = {int(r['wd']): r['c'] for r in weekday_rows}
    weekday_series = [
        {'label': STATS_WEEKDAY_LABELS[i], 'count': weekday_counts.get(i, 0)}
        for i in range(7)
    ]
    max_weekday = max((p['count'] for p in weekday_series), default=0)
    busiest_day = max(weekday_series, key=lambda p: p['count'])['label'] if max_weekday else None

    days_tracked = None
    if first_drip:
        try:
            first_date = datetime.fromisoformat(first_drip).date()
            days_tracked = max(1, (today - first_date).days)
        except ValueError:
            days_tracked = None
    avg_per_week = round(total_episodes / (days_tracked / 7), 1) if days_tracked else None

    return render_template(
        'stats.html',
        show_counts=show_counts, total_shows=total_shows,
        total_episodes=total_episodes, failure_count=failure_count,
        activity_series=activity_series, max_activity=max_activity,
        weekday_series=weekday_series, max_weekday=max_weekday, busiest_day=busiest_day,
        top_shows=[{'show_name': r['show_name'], 'count': r['c']} for r in top_shows],
        avg_per_week=avg_per_week,
    )


@app.route('/api/pool', methods=['GET'])
def get_pool():
    query = request.args.get('q', '').lower()

    pool_shows = [n for n, _pool in list_pool_folders()]

    if query:
        filtered = [s for s in pool_shows if query in s.lower()]
    else:
        filtered = pool_shows
    filtered.sort(key=str.lower)

    # Small poster thumbnails for the add-series search results - capped
    # the same way the pool page and genre recommendations are, so typing
    # a broad query against a cold cache doesn't fire off a TVDB call per
    # keystroke per folder. `shows` stays a plain list of names (unchanged
    # shape, since show_detail.html's queue datalist also reads this
    # endpoint and just wants strings); `posters` is an additive lookup
    # the add-series modal uses to show a thumbnail where one's available.
    posters = {}
    with closing(get_db()) as conn:
        for name in filtered[:POOL_RECOMMENDATION_SCAN_CAP]:
            poster_url = get_pool_folder_poster(conn, name)
            if poster_url:
                posters[name] = poster_url

    return jsonify({"shows": filtered, "posters": posters})


@app.route('/api/plan-options', methods=['GET'])
def api_plan_options():
    """Schedules that would finish a show by a target date. Takes either
    ?show=<pool folder> (a show being added) or ?show_id=<id> (one already
    dripping), plus target=YYYY-MM-DD and the schedule currently on screen
    (days=0,3 &per_drop=1), since the form may hold unsaved changes."""
    target = parse_target_date(request.args.get('target'))
    if not target:
        return jsonify({'status': 'error', 'message': 'pick a valid finish-by date.'}), 400
    today = today_local()
    if target < today:
        return jsonify({'status': 'error', 'message': 'that date has already passed.'}), 400

    days = parse_release_days(request.args.get('days'))
    try:
        per_drop = max(1, int(request.args.get('per_drop', 1)))
    except ValueError:
        per_drop = 1
    if not days:
        return jsonify({'status': 'error', 'message': 'pick at least one release day first.'}), 400

    ran_today = False
    exclude_id = None
    show_id = request.args.get('show_id', type=int)
    if show_id is not None:
        with closing(get_db()) as conn:
            row = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
            if not row:
                return jsonify({'status': 'error', 'message': 'show not found.'}), 404
            dripped = get_dripped_set(conn, show_id)
            excluded = get_excluded_set(conn, show_id)
        remaining_files = remaining_episode_files(row['vault_path'], dripped, excluded)
        ran_today = row['last_run_date'] == today.isoformat()
        exclude_id = show_id
    else:
        folder = request.args.get('show', '').strip()
        try:
            source_dir = safe_show_path(find_pool_for(folder) or POOL_DIR, folder)
        except ValueError:
            return jsonify({'status': 'error', 'message': 'unknown show.'}), 400
        remaining_files = remaining_episode_files(source_dir, set(), frozenset())

    remaining = len(distinct_episode_tags(remaining_files))
    if remaining == 0:
        return jsonify({'status': 'error', 'message': 'no episodes are waiting, so there is nothing to schedule.'}), 400

    first_drop = next_occurrence(today, days, inclusive=not ran_today)
    if first_drop and target < first_drop:
        return jsonify({'status': 'error',
                        'message': f"the first drop can't happen before {first_drop.strftime('%-d %b')}, so that date is too soon."}), 400

    options = build_plan_options(remaining, target, days, per_drop, weekday_load(exclude_id), ran_today)
    if not options:
        return jsonify({'status': 'error',
                        'message': f"{remaining} episodes can't be fitted by {target.strftime('%-d %b')} with this setup."}), 400
    return jsonify({
        'status': 'success', 'remaining': remaining,
        'options': [{
            'key': o['key'], 'label': o['label'], 'days': o['days'], 'per_drop': o['per_drop'],
            'days_display': format_release_days(','.join(map(str, o['days']))),
            'end': o['end'].isoformat(), 'end_display': o['end'].strftime('%-d %b'),
        } for o in options],
    })


@app.route('/api/suggest-release-day', methods=['GET'])
def api_suggest_release_day():
    """Backs the add-series modal's day suggestion: which weekday a show
    being promoted from the pool should drip on, load-balanced against
    what's already scheduled (see suggest_release_day)."""
    folder_name = request.args.get('show', '').strip()
    candidate_genres = []
    if folder_name:
        with closing(get_db()) as conn:
            tvdb_id = resolve_pool_folder_tvdb_id(conn, folder_name)
            if tvdb_id:
                candidate_genres = get_genre_data_for_tvdb_id(conn, tvdb_id).get('genres', [])

    day, reason = suggest_release_day(candidate_genres=candidate_genres)
    return jsonify({'day': day, 'reason': reason})


@app.route('/api/recommendations/<int:show_id>', methods=['GET'])
def api_recommendations(show_id):
    """Pool shows genre-matched against show_id, for the 'up next' panel on
    its detail page. See get_recommendations_for_show for the matching
    logic and _migrate_v10_genre_recommendation_cache for the caching."""
    result = get_recommendations_for_show(show_id)
    if result['status'] == 'not_found':
        return jsonify(result), 404
    return jsonify(result), 200


@app.route('/api/suggestions/dismiss', methods=['POST'])
def api_suggestion_dismiss():
    """'Not interested': hide a pool show from suggestions for 90 days."""
    name = ((request.get_json(silent=True) or {}).get('name') or '').strip()
    if not name:
        return jsonify({"status": "error", "message": "name is required"}), 400
    until = (today_local() + timedelta(days=SUGGEST_DISMISS_DAYS)).isoformat()
    with closing(get_db()) as conn:
        conn.execute(
            f"""INSERT INTO {SUGGESTION_FEEDBACK_TABLE} (name_key, show_name, dismissed_until) VALUES (?, ?, ?)
                ON CONFLICT(name_key) DO UPDATE SET dismissed_until = excluded.dismissed_until""",
            (name.lower(), name, until))
        conn.commit()
    return jsonify({"status": "success", "until": until})


@app.route('/api/suggestions/restore', methods=['POST'])
def api_suggestion_restore():
    name = ((request.get_json(silent=True) or {}).get('name') or '').strip()
    if not name:
        return jsonify({"status": "error", "message": "name is required"}), 400
    with closing(get_db()) as conn:
        conn.execute(f"UPDATE {SUGGESTION_FEEDBACK_TABLE} SET dismissed_until = NULL, shown_weeks = 0 WHERE name_key = ?", (name.lower(),))
        conn.commit()
    return jsonify({"status": "success"})


@app.route('/api/suggestions/dismissed', methods=['GET'])
def api_suggestions_dismissed():
    today_iso = today_local().isoformat()
    with closing(get_db()) as conn:
        rows = conn.execute(
            f"SELECT show_name, dismissed_until FROM {SUGGESTION_FEEDBACK_TABLE} "
            f"WHERE dismissed_until > ? ORDER BY show_name COLLATE NOCASE", (today_iso,)).fetchall()
    return jsonify({"dismissed": [{"name": r['show_name'], "until": r['dismissed_until']} for r in rows]})


def safe_show_path(root_dir, show_name):
    """Resolves show_name against root_dir and guarantees the result stays
    inside it, or raises ValueError.

    Previously /api/inspect and /promote joined the raw show_name straight
    onto POOL_DIR/VAULT_DIR with no check. A show_name of '..' resolved to
    POOL_DIR's own parent, and '../../secret' escaped further still - with no
    authentication in front of this app, that's reachable from anything on
    the LAN. os.path.basename alone isn't enough here, because a name with no
    slashes at all - just '..' - already IS its own basename and would sail
    through unchanged; the check has to be on the resolved, normalised path,
    not on the input string's shape."""
    root_dir = os.path.abspath(root_dir)
    candidate = os.path.abspath(os.path.join(root_dir, show_name))
    if os.path.commonpath([root_dir, candidate]) != root_dir:
        raise ValueError(f"'{show_name}' resolves outside the allowed directory")
    return candidate


@app.route('/api/tvdb-search', methods=['GET'])
def api_tvdb_search():
    """Searches TVDB for a show name, for the promote/edit UI to let the
    user pick the right match (important for common titles that have
    several distinct shows with the same name)."""
    query = request.args.get('q', '').strip()
    if not query:
        return jsonify({"status": "error", "message": "q is required"}), 400
    results, err = tvdb_search_series(query)
    if err:
        return jsonify({"status": "error", "message": err}), 502
    return jsonify({"status": "success", "results": results})


@app.route('/api/tvdb-link/<int:show_id>', methods=['POST'])
def api_tvdb_link(show_id):
    """Links a show to a specific TVDB id, fetching and storing its poster.
    Called after the user picks a match from /api/tvdb-search results."""
    tvdb_id = request.form.get('tvdb_id', type=int)
    if not tvdb_id:
        return jsonify({"status": "error", "message": "tvdb_id is required"}), 400

    details, err = tvdb_get_series_details(tvdb_id)
    if err or not details:
        return jsonify({"status": "error", "message": err or "Could not fetch series details."}), 502

    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT show_name, poster_url FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Show not found"}), 404

        # Re-linking to a different show replaces the poster - clean up the
        # old cached file first so POSTERS_DIR doesn't accumulate orphans.
        delete_cached_poster(row['poster_url'])

        local_poster_url = cache_poster_locally(show_id, details['poster_url'])
        conn.execute(
            f"UPDATE {TABLE_NAME} SET tvdb_id = ?, poster_url = ? WHERE id = ?",
            (tvdb_id, local_poster_url, show_id)
        )
        conn.commit()

    return jsonify({
        "status": "success",
        "message": f"Linked to TVDB: {details['name']}",
        "poster_url": local_poster_url,
        "season_episode_counts": details['season_episode_counts'],
    })


@app.route('/api/tvdb-unlink/<int:show_id>', methods=['POST'])
def api_tvdb_unlink(show_id):
    """Clears a show's TVDB link/poster, for when a match was wrong."""
    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT poster_url FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
        if row:
            delete_cached_poster(row['poster_url'])
        conn.execute(f"UPDATE {TABLE_NAME} SET tvdb_id = NULL, poster_url = NULL WHERE id = ?", (show_id,))
        conn.commit()
    return jsonify({"status": "success", "message": "Unlinked."})


@app.route('/api/test-tvdb', methods=['POST'])
def api_test_tvdb():
    """Settings page 'Test Connection' button - confirms the API key
    actually works without needing to link a real show.

    Tests whatever is currently in the form fields, sent along with the
    request, rather than only the last-SAVED value - a key typed but not
    yet saved would otherwise be silently ignored in favour of testing an
    empty or stale saved value, which is a confusing failure with no
    corresponding log line to explain it."""
    api_key = request.form.get('tvdb_api_key', '').strip()
    pin = request.form.get('tvdb_pin', '').strip()
    log.info("Testing TVDB connection (key provided: %s, pin provided: %s)...", bool(api_key), bool(pin))
    token, err = tvdb_get_token(override_api_key=api_key, override_pin=pin)
    if err:
        log.warning("TVDB test connection failed: %s", err)
        return jsonify({"status": "error", "message": err}), 400
    log.info("TVDB test connection succeeded.")
    return jsonify({"status": "success", "message": "TVDB connection OK - token acquired."})


@app.route('/api/inspect', methods=['GET'])
def api_inspect():
    """Called when a show is selected in the promote modal, before
    committing. Scans the pool folder for SxxExx-pattern files so the user
    sees an episode/season count (or a warning if nothing matches) before
    moving anything."""
    show_name = request.args.get('show', '').strip()
    if not show_name:
        return jsonify({"status": "error", "message": "show is required"}), 400

    try:
        source_dir = safe_show_path(find_pool_for(show_name) or POOL_DIR, show_name)
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400

    if not os.path.isdir(source_dir):
        return jsonify({"status": "error", "message": "Show not found in pool"}), 404

    episodes = scan_episode_files(source_dir)
    seasons = sorted({e['season'] for e in episodes})
    distinct_eps = len({(e['season'], e['episode']) for e in episodes})

    # Promoting a 200GB show previously gave no indication of what was
    # about to move. Deduplicated by abs_path since scan_episode_files can
    # return multiple entries for one file (a combo episode covers several
    # tags); counting it once per tag would double the real size.
    unique_paths = {e['abs_path'] for e in episodes}
    total_bytes = 0
    for p in unique_paths:
        try:
            total_bytes += os.path.getsize(p)
        except OSError:
            pass

    warning = None
    if distinct_eps == 0:
        warning = "No files matching an SxxExx pattern were found - the drip job wouldn't have anything to move."

    # Disk space check on the destination. The promote dialog shows the size of what's
    # about to move but never checked whether there was room for it -
    # a large show promoted onto a nearly-full vault drive would previously
    # fail partway through the move with a confusing error, rather than a
    # clear warning upfront. shutil.disk_usage reports the filesystem VAULT_DIR
    # lives on, which is what actually matters, not POOL_DIR's filesystem.
    try:
        os.makedirs(VAULT_DIR, exist_ok=True)
        free_bytes = shutil.disk_usage(VAULT_DIR).free
    except OSError:
        free_bytes = None

    space_warning = None
    if free_bytes is not None and total_bytes > 0 and total_bytes > free_bytes:
        space_warning = (
            f"This show is {format_bytes_human(total_bytes)} but the vault drive only has "
            f"{format_bytes_human(free_bytes)} free - promoting it may fail partway through."
        )

    return jsonify({
        "status": "success",
        "episode_count": distinct_eps,
        "seasons": seasons,
        "warning": warning,
        "total_bytes": total_bytes,
        "free_bytes": free_bytes,
        "space_warning": space_warning,
    })


def promote_show_internal(show_name, release_days_str, episodes_per_drop, target_end_date=None, plan_mode=None):
    """The actual promote logic, shared by the /promote HTTP route and the
    show-queue auto-promotion. Extracted so the two can't drift apart the
    way process_show_drip and preview_show_drip once did - a queued
    show being promoted automatically must behave identically to one
    promoted by hand.

    Returns (success: bool, message: str, new_show_id: int|None, status_code: int).
    The status code is explicit rather than left for the caller to guess
    from the message text - guessing via 'not found' in message broke once
    already, misclassifying a genuine server-side move failure (disk error)
    as a 400 client error instead of a 500, since its message happened not
    to contain that substring."""
    try:
        source_pool = find_pool_for(show_name) or POOL_DIR
        source_dir = safe_show_path(source_pool, show_name)
        vault_path = safe_show_path(VAULT_DIR, show_name)
        plex_path = safe_show_path(PLEX_BASE_DIR, show_name)
    except ValueError as e:
        return False, str(e), None, 400

    try:
        release_day_ints = sorted({int(d) for d in release_days_str.split(',') if d != ''})
        if not release_day_ints or any(not (0 <= d <= 6) for d in release_day_ints):
            raise ValueError
    except ValueError:
        return False, "At least one valid release day is required", None, 400

    try:
        episodes_per_drop = int(episodes_per_drop)
        if episodes_per_drop < 1:
            raise ValueError
    except ValueError:
        return False, "episodes_per_drop must be a positive integer", None, 400

    target_iso, plan_mode = normalize_target_plan(target_end_date, plan_mode)

    with closing(get_db()) as conn:
        cursor = conn.cursor()

        existing = cursor.execute(
            f"SELECT id FROM {TABLE_NAME} WHERE show_name = ?", (show_name,)
        ).fetchone()
        if existing:
            return False, f"'{show_name}' is already an active drip", None, 400

        if not os.path.isdir(source_dir):
            return False, f"'{show_name}' was not found in the pool directory", None, 404

        if os.path.exists(vault_path):
            return False, f"Vault path already exists for '{show_name}'", None, 409

        # The row is written before the files move, so a failure during the
        # move can be rolled back to leave no record.
        cursor.execute(f"""
            INSERT INTO {TABLE_NAME}
                (show_name, vault_path, plex_path, release_day, release_days, current_season,
                 current_episode, episodes_per_drop, last_run_date, target_end_date, plan_mode, pool_dir)
            VALUES (?, ?, ?, ?, ?, 1, 0, ?, NULL, ?, ?, ?)
        """, (show_name, vault_path, plex_path, release_day_ints[0], release_days_str, episodes_per_drop,
              target_iso, plan_mode, source_pool))
        new_id = cursor.lastrowid

        try:
            os.makedirs(VAULT_DIR, exist_ok=True)
            shutil.move(source_dir, vault_path)
        except Exception as move_err:
            conn.rollback()
            log.error("Promote failed while moving '%s' into the vault: %s", show_name, move_err)
            # 500, not 400/404 - the request itself was fine, the filesystem
            # operation failed, which is not the caller's fault.
            return False, f"Could not move '{show_name}' into the vault: {move_err}", None, 500

        clear_dripped(conn, new_id)
        conn.execute(f"DELETE FROM {UP_NEXT_TABLE} WHERE name_key = ?", (show_name.lower(),))
        log_history(conn, new_id, show_name, 'promoted',
                    f"Moved from pool into vault ({episodes_per_drop}/drop, {format_release_days(release_days_str)})")
        conn.commit()

    send_notification('promoted', f"➕ '{show_name}' was added to the drip schedule.")
    sync_discord_schedule_message_async()
    sync_sonarr_path_async(new_id, show_name, _promoted_tvdb_id(new_id), source_dir, plex_path if sonarr_target_field() == 'plex_path' else vault_path)
    return True, f"{show_name} successfully promoted!", new_id, 200


@app.route('/promote', methods=['POST'])
def promote():
    show_name = request.form.get('show_name')
    release_days_raw = request.form.getlist('release_days') or [request.form.get('release_day', '0')]
    episodes_per_drop_raw = request.form.get('episodes_per_drop', '1')

    if not show_name:
        return jsonify({"status": "error", "message": "Show name is required"}), 400

    release_day_ints_raw = [d for d in release_days_raw if d != '']
    release_days_str = ",".join(release_day_ints_raw)

    try:
        ok, message, new_id, status_code = promote_show_internal(
            show_name, release_days_str, episodes_per_drop_raw,
            request.form.get('target_end_date'), request.form.get('plan_mode'))
        return jsonify({"status": "success" if ok else "error", "message": message}), status_code
    except Exception as e:
        log.error("Promote failed: %s", e)
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/preview/<int:show_id>', methods=['GET'])
def api_preview(show_id):
    """Dry-run preview for a single show - reports what the next drip run
    would do without touching the filesystem or database."""
    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
    if not row:
        return jsonify({"status": "error", "message": "Show not found"}), 404
    result = preview_show_drip(dict(row))
    return jsonify({"status": "success", **result}), 200


@app.route('/toggle-pause/<int:show_id>', methods=['POST'])
def toggle_pause(show_id):
    flash_msg, flash_kind, new_val, ok = "Show not found", "error", None, False
    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT paused, show_name FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
        if row:
            new_val = 0 if row['paused'] else 1
            conn.execute(f"UPDATE {TABLE_NAME} SET paused = ? WHERE id = ?", (new_val, show_id))
            log_history(conn, show_id, row['show_name'], 'paused' if new_val else 'resumed', '')
            conn.commit()
            flash_msg = f"'{row['show_name']}' {'paused' if new_val else 'resumed'}."
            flash_kind, ok = "success", True
    sync_discord_schedule_message_async()

    # The dashboard's pause button now calls this via fetch() and
    # swaps the row in place, rather than a full page reload that loses
    # scroll position and the filter box's contents. The plain <form> POST
    # fallback (no-JS, or the old behaviour) still works via the redirect.
    if request.headers.get('X-Requested-With') == 'fetch':
        status = 200 if ok else 404
        return jsonify({
            "status": "success" if ok else "error",
            "message": flash_msg,
            "paused": bool(new_val) if new_val is not None else None,
        }), status

    return redirect(url_for('index', flash=flash_msg, flash_kind=flash_kind))


@app.route('/history')
def history_page():
    PAGE_SIZE = 50
    show_filter = request.args.get('show', '').strip() or None
    action_filter = request.args.get('action', '').strip() or None
    text_filter = request.args.get('q', '').strip() or None
    try:
        days_filter = int(request.args.get('days', 0)) or None
        if days_filter is not None and not 1 <= days_filter <= 3650:
            days_filter = None
    except (TypeError, ValueError):
        days_filter = None
    try:
        page = max(1, int(request.args.get('page', 1)))
    except (TypeError, ValueError):
        page = 1

    events, total = load_history(
        limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE,
        show_name=show_filter, action=action_filter, text=text_filter, days=days_filter,
    )
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, total_pages)

    # For the action-type filter dropdown - every distinct action ever
    # logged, not a hardcoded list that would go stale if a new action type
    # is added later (as happened with 'deleted' and 'failed').
    with closing(get_db()) as conn:
        all_actions = sorted(r['action'] for r in conn.execute(
            f"SELECT DISTINCT action FROM {HISTORY_TABLE}"
        ).fetchall())

    return render_template(
        'history.html', events=events, total=total, page=page, total_pages=total_pages,
        show_filter=show_filter or '', action_filter=action_filter or '', text_filter=text_filter or '', days_filter=days_filter or 0,
        all_actions=all_actions, undoable_ids={d['id'] for d in get_undoable_drips()}, undo_days=UNDO_WINDOW_DAYS,
    )


@app.route('/settings', methods=['GET', 'POST'])
def settings_page():
    if request.method == 'POST':
        try:
            hour = int(request.form.get('drip_hour', 3))
            minute = int(request.form.get('drip_minute', 0))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
        except ValueError:
            hour, minute = 3, 0

        set_setting('drip_hour', hour)
        set_setting('drip_minute', minute)
        try:
            grace = int(request.form.get('cooldown_grace_days', 7))
            if not (0 <= grace <= 365):
                raise ValueError
        except ValueError:
            grace = 7
        set_setting('cooldown_grace_days', grace)
        set_setting('auto_queue_enabled', '1' if request.form.get('auto_queue_enabled') == 'on' else '0')
        set_setting('webhook_url', request.form.get('webhook_url', '').strip())
        set_setting('dry_run', '1' if request.form.get('dry_run') == 'on' else '0')
        new_tvdb_key = request.form.get('tvdb_api_key', '').strip()
        if new_tvdb_key != get_setting('tvdb_api_key', ''):
            set_setting('tvdb_token', '')
            set_setting('tvdb_token_expires', '')
        set_setting('tvdb_api_key', new_tvdb_key)
        set_setting('tvdb_pin', request.form.get('tvdb_pin', '').strip())
        set_setting('sonarr_url', request.form.get('sonarr_url', '').strip())
        set_setting('sonarr_api_key', request.form.get('sonarr_api_key', '').strip())
        set_setting('sonarr_sync_paths', '1' if request.form.get('sonarr_sync_paths') == 'on' else '0')
        set_setting('sonarr_target', 'vault' if request.form.get('sonarr_target') == 'vault' else 'plex')
        set_setting('sonarr_path_map', request.form.get('sonarr_path_map', '').strip())
        set_setting('notify_on_drip', '1' if request.form.get('notify_on_drip') == 'on' else '0')
        set_setting('notify_on_failure', '1' if request.form.get('notify_on_failure') == 'on' else '0')
        set_setting('notify_on_missed_run', '1' if request.form.get('notify_on_missed_run') == 'on' else '0')

        digest_enabled = request.form.get('digest_enabled') == 'on'
        try:
            digest_hour = int(request.form.get('digest_hour', 8))
            digest_minute = int(request.form.get('digest_minute', 0))
            if not (0 <= digest_hour <= 23 and 0 <= digest_minute <= 59):
                raise ValueError
        except ValueError:
            digest_hour, digest_minute = 8, 0
        set_setting('digest_enabled', '1' if digest_enabled else '0')
        set_setting('digest_hour', digest_hour)
        set_setting('digest_minute', digest_minute)
        reschedule_digest_job(digest_enabled, digest_hour, digest_minute)

        weekly_enabled = request.form.get('weekly_digest_enabled') == 'on'
        try:
            weekly_hour = int(request.form.get('weekly_digest_hour', 9))
            if not 0 <= weekly_hour <= 23:
                raise ValueError
        except ValueError:
            weekly_hour = 9
        set_setting('weekly_digest_enabled', '1' if weekly_enabled else '0')
        set_setting('weekly_digest_hour', weekly_hour)
        reschedule_weekly_digest_job(weekly_enabled, weekly_hour)

        set_setting('auto_backup_enabled', '1' if request.form.get('auto_backup_enabled') == 'on' else '0')
        theme_pref = request.form.get('theme_preference', 'auto')
        if theme_pref not in ('auto', 'dark', 'light'):
            theme_pref = 'auto'
        set_setting('theme_preference', theme_pref)
        try:
            retention = max(1, min(int(request.form.get('backup_retention_count', 7)), 90))
        except (TypeError, ValueError):
            retention = 7
        set_setting('backup_retention_count', str(retention))

        new_discord_url = request.form.get('discord_webhook_url', '').strip()
        # A changed webhook points at a different message thread entirely -
        # the stored schedule_message_id belongs to the OLD one. Left in
        # place, it only worked because of the 404 fallback in
        # sync_discord_schedule_message (PATCH fails, falls through to
        # POST), which meant a wasted request and a "Live" status that
        # wasn't true until the next sync actually ran.
        if new_discord_url != get_setting('discord_webhook_url', ''):
            set_setting('schedule_message_id', '')
        set_setting('discord_webhook_url', new_discord_url)

        reschedule_drip_job(hour, minute)
        sync_discord_schedule_message_async()
        return redirect(url_for('settings_page', flash='Settings saved', flash_kind='success'))

    scheduler = _scheduler_holder.get('scheduler')
    next_run = None
    job = scheduler.get_job(SCHEDULER_JOB_ID) if scheduler else None
    if job and job.next_run_time:
        next_run = job.next_run_time.strftime('%Y-%m-%d %H:%M %Z')

    next_digest_run = None
    digest_job = scheduler.get_job(DIGEST_JOB_ID) if scheduler else None
    if digest_job and digest_job.next_run_time:
        next_digest_run = digest_job.next_run_time.strftime('%Y-%m-%d %H:%M %Z')

    settings = {
        'drip_hour': get_setting('drip_hour', '3'),
        'drip_minute': get_setting('drip_minute', '0'),
        'webhook_url': get_setting('webhook_url', ''),
        'discord_webhook_url': get_setting('discord_webhook_url', ''),
        'last_job_run': get_setting('last_job_run', ''),
        'dry_run': get_setting('dry_run', '0') == '1',
        'tvdb_api_key': get_setting('tvdb_api_key', ''),
        'tvdb_pin': get_setting('tvdb_pin', ''),
        'sonarr_url': get_setting('sonarr_url', ''),
        'sonarr_api_key': get_setting('sonarr_api_key', ''),
        'auto_queue_enabled': get_setting('auto_queue_enabled', '1') == '1',
        'sonarr_sync_paths': get_setting('sonarr_sync_paths', '1') == '1',
        'sonarr_path_map': get_setting('sonarr_path_map', ''),
        'sonarr_target': get_setting('sonarr_target', 'plex'),
        'notify_on_drip': get_setting('notify_on_drip', '1') == '1',
        'notify_on_failure': get_setting('notify_on_failure', '1') == '1',
        'notify_on_missed_run': get_setting('notify_on_missed_run', '1') == '1',
        'cooldown_grace_days': get_cooldown_grace_days(),
        'digest_enabled': get_setting('digest_enabled', '0') == '1',
        'digest_hour': get_setting('digest_hour', '8'),
        'weekly_digest_enabled': get_setting('weekly_digest_enabled', '1') == '1',
        'weekly_digest_hour': get_setting('weekly_digest_hour', '9'),
        'digest_minute': get_setting('digest_minute', '0'),
        'auto_backup_enabled': get_setting('auto_backup_enabled', '0') == '1',
        'backup_retention_count': get_setting('backup_retention_count', '7'),
        'last_auto_backup': get_setting('last_auto_backup', ''),
        'theme_preference': get_setting('theme_preference', 'auto'),
    }
    discord_configured = bool(parse_discord_webhook(settings['discord_webhook_url']))
    discord_message_live = discord_configured and bool(get_setting('schedule_message_id', '').strip())
    return render_template(
        'settings.html', settings=settings, next_run=next_run, next_digest_run=next_digest_run,
        plex_configured=bool(PLEX_URL and PLEX_TOKEN),
        discord_configured=discord_configured, discord_message_live=discord_message_live,
        container_tz=str(LOCAL_TZ),
        ical_feed_url=request.url_root.rstrip('/') + url_for('serve_calendar_ics'),
    )


@app.route('/schedule')
def schedule_page():
    # Previously an unguarded int() - '?weeks=abc' was a 500 and
    # '?weeks=99999' was a very long filesystem walk.
    try:
        weeks_ahead = int(request.args.get('weeks', 6))
    except (TypeError, ValueError):
        weeks_ahead = 6
    weeks_ahead = max(1, min(weeks_ahead, 52))

    events = project_schedule(weeks_ahead=weeks_ahead)
    grouped = {}
    for ev in events:
        grouped.setdefault(ev['date'].isoformat(), []).append(ev)
    ordered_dates = sorted(grouped.keys())

    # "2026-09-11" as a heading reads like a bug report. Rendered here
    # rather than in the template because strftime's weekday/month names
    # depend on locale, which is a server-side concern.
    day_labels = {d: date.fromisoformat(d).strftime('%A %-d %B') for d in ordered_dates}
    tomorrow_str = (today_local() + timedelta(days=1)).isoformat()

    return render_template(
        'schedule.html', grouped=grouped, ordered_dates=ordered_dates,
        weeks_ahead=weeks_ahead, today_str=today_local().isoformat(),
        day_labels=day_labels, tomorrow_str=tomorrow_str,
    )


@app.route('/api/run-drip', methods=['POST'])
def api_run_drip():
    """Manual trigger for testing the drip cycle without waiting for the
    scheduled 3am run or the actual release day."""
    try:
        dry_run = get_setting('dry_run', '0') == '1'
        outcome = run_drip_job()
        parts = []
        if outcome['ran']:
            parts.append(f"{len(outcome['ran'])} show(s) {'previewed (dry run)' if dry_run else 'dripped'}")
        if outcome['errors']:
            parts.append(f"{len(outcome['errors'])} failed")
        message = ", ".join(parts) if parts else "Nothing was due to drip"
        status = "error" if outcome['errors'] and not outcome['ran'] else "success"
        return jsonify({"status": status, "message": message}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/sync-discord-schedule', methods=['POST'])
def api_sync_discord_schedule():
    """Manually re-posts/edits the persistent Discord schedule message -
    used by the 'Sync Now' button in Settings to test the webhook URL and
    give the user real feedback (configured / not configured / failed)."""
    try:
        result = sync_discord_schedule_message()
        http_status = 200 if result['status'] in ('ok', 'skipped') else 400
        return jsonify({"status": result['status'], "message": result['detail']}), http_status
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/bulk/pause', methods=['POST'])
def api_bulk_pause():
    """Bulk pause/resume - Sonarr's Series Editor multi-select equivalent.
    'paused' in the request body means pause everything selected; false
    means resume everything selected, rather than toggling each show
    individually (which could pause some and resume others depending on
    their current state)."""
    ids = request.get_json(silent=True) or {}
    show_ids = ids.get('show_ids', [])
    new_paused = 1 if ids.get('paused', True) else 0
    if not show_ids:
        return jsonify({"status": "error", "message": "No shows selected"}), 400

    updated = 0
    with closing(get_db()) as conn:
        for show_id in show_ids:
            row = conn.execute(f"SELECT show_name FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
            if not row:
                continue
            conn.execute(f"UPDATE {TABLE_NAME} SET paused = ? WHERE id = ?", (new_paused, show_id))
            log_history(conn, show_id, row['show_name'], 'paused' if new_paused else 'resumed', 'bulk action')
            updated += 1
        conn.commit()
    sync_discord_schedule_message_async()

    verb = 'paused' if new_paused else 'resumed'
    return jsonify({"status": "success", "message": f"{updated} show(s) {verb}."})


@app.route('/api/bulk/edit', methods=['POST'])
def api_bulk_edit():
    """Bulk change of release day and/or episodes per drop. Either field may
    be omitted to leave it alone. A release day replaces the show's days with
    that single weekday (0=Monday ... 6=Sunday)."""
    data = request.get_json(silent=True) or {}
    show_ids = data.get('show_ids', [])
    if not show_ids:
        return jsonify({"status": "error", "message": "No shows selected"}), 400
    sets, params, parts = [], [], []
    if data.get('release_day') not in (None, ''):
        try:
            day = int(data['release_day'])
            if not 0 <= day <= 6:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Release day must be 0 (Mon) to 6 (Sun)."}), 400
        sets += ["release_day = ?", "release_days = ?"]
        params += [day, str(day)]
        parts.append(f"release day {WEEKDAY_NAMES[day]}")
    if data.get('episodes_per_drop') not in (None, ''):
        try:
            per = int(data['episodes_per_drop'])
            if not 1 <= per <= 50:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Episodes per drop must be 1 to 50."}), 400
        sets.append("episodes_per_drop = ?")
        params.append(per)
        parts.append(f"{per} per drop")
    if not sets:
        return jsonify({"status": "error", "message": "Pick a release day or an episodes-per-drop value."}), 400

    updated = 0
    with closing(get_db()) as conn:
        for show_id in show_ids:
            row = conn.execute(f"SELECT show_name FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
            if not row:
                continue
            conn.execute(f"UPDATE {TABLE_NAME} SET {', '.join(sets)} WHERE id = ?", params + [show_id])
            log_history(conn, show_id, row['show_name'], 'edited', 'bulk action: ' + ', '.join(parts))
            updated += 1
        conn.commit()
    sync_discord_schedule_message_async()
    return jsonify({"status": "success", "message": f"{updated} show(s) updated ({', '.join(parts)})."})


@app.route('/api/bulk/delete', methods=['POST'])
def api_bulk_delete():
    """Bulk delete. Reuses the same per-show logic as the single delete
    route (safe_show_path check, merge_directory, history logging) rather
    than a shortcut path, so a bulk delete gets exactly the same safety
    checks a single one does."""
    ids = request.get_json(silent=True) or {}
    show_ids = ids.get('show_ids', [])
    if not show_ids:
        return jsonify({"status": "error", "message": "No shows selected"}), 400

    succeeded, failed = 0, 0
    deleted_ids = []
    with closing(get_db()) as conn:
        for show_id in show_ids:
            row = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
            if not row:
                continue
            show = dict(row)
            try:
                dest = safe_show_path(return_pool_dir(show), show['show_name'])
            except ValueError:
                failed += 1
                continue
            merge_directory(show['vault_path'], dest)
            merge_directory(show['plex_path'], dest)
            clear_dripped(conn, show_id)
            conn.execute(f"DELETE FROM {TABLE_NAME} WHERE id = ?", (show_id,))
            log_history(conn, show_id, show['show_name'], 'deleted', 'bulk action')
            succeeded += 1
            deleted_ids.append(show_id)
        conn.commit()
    sync_discord_schedule_message_async()
    for deleted_id in deleted_ids:
        check_and_advance_queue(trigger_show_id=deleted_id)

    msg = f"{succeeded} show(s) removed."
    if failed:
        msg += f" {failed} could not be removed safely."
    return jsonify({"status": "success" if succeeded else "error", "message": msg})


@app.route('/api/bulk/drip-now', methods=['POST'])
def api_bulk_drip_now():
    """Bulk 'drip now' - runs the forced-drip path for each selected show
    in turn, aggregating the outcome into one summary rather than one
    toast per show."""
    ids = request.get_json(silent=True) or {}
    show_ids = ids.get('show_ids', [])
    if not show_ids:
        return jsonify({"status": "error", "message": "No shows selected"}), 400

    ran, errors, not_found = 0, 0, 0
    for show_id in show_ids:
        outcome = run_drip_job(force_show_id=show_id)
        if outcome['not_found']:
            not_found += 1
        elif outcome['errors']:
            errors += 1
        elif outcome['ran']:
            ran += 1

    parts = []
    if ran: parts.append(f"{ran} dripped")
    if errors: parts.append(f"{errors} failed")
    if not_found: parts.append(f"{not_found} not found")
    return jsonify({"status": "success" if ran else "error", "message": ", ".join(parts) or "Nothing happened"})


@app.route('/api/undoable-drips', methods=['GET'])
def api_undoable_drips():
    return jsonify({"status": "success", "days": UNDO_WINDOW_DAYS, "drips": get_undoable_drips()})


@app.route('/api/undo-drip/<int:history_id>', methods=['POST'])
def api_undo_drip(history_id):
    """Puts back any drip from the last week (not just the latest)."""
    if history_id not in {d['id'] for d in get_undoable_drips()}:
        return jsonify({"status": "error", "message": f"That drip can't be undone - it is older than {UNDO_WINDOW_DAYS} days, was already undone, or its show has gone."}), 400
    try:
        ok, message = undo_drip(history_id)
    except Exception as e:
        log.error("Undo failed: %s", e)
        return jsonify({"status": "error", "message": str(e)}), 500
    return jsonify({"status": "success" if ok else "error", "message": message}), (200 if ok else 400)


@app.route('/api/undo-last-drip', methods=['GET', 'POST'])
def api_undo_last_drip():
    """GET reports whether there's anything undoable (used to decide whether
    to show the button at all); POST actually performs it."""
    undoable = get_undoable_drip()

    if request.method == 'GET':
        return jsonify({"status": "success", "undoable": undoable})

    if not undoable:
        return jsonify({"status": "error", "message": "Nothing to undo."}), 400

    try:
        ok, message = undo_drip(undoable['id'])
        return jsonify({"status": "success" if ok else "error", "message": message}), (200 if ok else 400)
    except Exception as e:
        log.error("Undo failed: %s", e)
        return jsonify({"status": "error", "message": str(e)}), 500


BACKUPS_DIR = os.path.join(os.path.dirname(DB_FILE), 'backups')


def create_db_backup(destination_dir=None):
    """Snapshots the database via SQLite's own backup API (not a plain file
    copy, which could miss uncommitted WAL data) and returns the path
    written. Used by both the manual 'download backup' button and the
    automatic scheduled backup.

    Filenames include microseconds and fall back to a numeric suffix if a
    collision somehow still occurs - a second-resolution timestamp alone
    can collide when two backups happen within the same second (a manual
    'backup now' click landing in the same second as the scheduled one,
    for instance), which would otherwise silently overwrite one backup
    with another rather than keeping both."""
    destination_dir = destination_dir or BACKUPS_DIR
    os.makedirs(destination_dir, exist_ok=True)
    timestamp = now_local().strftime('%Y%m%d-%H%M%S-%f')
    filename = f'unbinge-backup-{timestamp}.db'
    path = os.path.join(destination_dir, filename)
    suffix = 1
    while os.path.exists(path):
        path = os.path.join(destination_dir, f'unbinge-backup-{timestamp}-{suffix}.db')
        suffix += 1

    src = sqlite3.connect(DB_FILE)
    dest = sqlite3.connect(path)
    with dest:
        src.backup(dest)
    src.close()
    dest.close()
    return path


# Old backups created before the Driparr->Unbinge rename are still named
# "driparr-backup-*.db" on disk - they're recognized here too so pruning
# and the Settings backup list don't silently orphan pre-rename backups.
BACKUP_FILENAME_PREFIXES = ('unbinge-backup-', 'driparr-backup-')


def _is_backup_filename(filename):
    return filename.endswith('.db') and filename.startswith(BACKUP_FILENAME_PREFIXES)


def prune_old_backups(keep=7):
    """Deletes all but the most recent `keep` backups in BACKUPS_DIR. Called
    after every scheduled backup so the directory doesn't grow forever -
    Sonarr's own backup retention works the same way (a fixed count, not
    a fixed age, since 'keep the last 7' is easier to reason about than
    'keep 30 days worth' when backup frequency might change)."""
    if not os.path.isdir(BACKUPS_DIR):
        return
    backups = sorted(
        (f for f in os.listdir(BACKUPS_DIR) if _is_backup_filename(f)),
        reverse=True
    )
    for old in backups[keep:]:
        try:
            os.remove(os.path.join(BACKUPS_DIR, old))
            log.info("Pruned old backup: %s", old)
        except OSError as e:
            log.warning("Could not prune backup %s: %s", old, e)


def run_scheduled_backup_if_due():
    """Runs at most once per day, right before the drip job, if automatic
    backups are enabled. Checked against a stored last-backup timestamp
    rather than relying on the scheduler firing at exactly the right
    time, so a missed day (container was down) doesn't skip the backup
    on the next run that actually happens."""
    if get_setting('auto_backup_enabled', '0') != '1':
        return
    last = get_setting('last_auto_backup', '')
    if last:
        try:
            if (now_local() - datetime.fromisoformat(last)).total_seconds() < 20 * 3600:
                return  # already backed up recently enough
        except ValueError:
            pass

    try:
        path = create_db_backup()
        keep = int(get_setting('backup_retention_count', '7') or 7)
        prune_old_backups(keep=keep)
        set_setting('last_auto_backup', now_local().isoformat())
        log.info("Automatic backup created: %s", path)
    except Exception as e:
        log.error("Automatic backup failed: %s", e)


@app.route('/api/run-backup-now', methods=['POST'])
def api_run_backup_now():
    """Manually creates a backup into BACKUPS_DIR immediately, applying the
    same retention rule as the scheduled one - distinct from the
    /api/backup-db download, which writes to a temp file for one-off
    download without touching the rotation."""
    try:
        path = create_db_backup()
        keep = int(get_setting('backup_retention_count', '7') or 7)
        prune_old_backups(keep=keep)
        set_setting('last_auto_backup', now_local().isoformat())
        return jsonify({"status": "success", "message": f"Backup created: {os.path.basename(path)}"})
    except Exception as e:
        log.error("Manual scheduled-style backup failed: %s", e)
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/backups', methods=['GET'])
def api_list_backups():
    """Lists existing rotated backups, for display in Settings."""
    if not os.path.isdir(BACKUPS_DIR):
        return jsonify({"status": "success", "backups": []})
    files = sorted(
        (f for f in os.listdir(BACKUPS_DIR) if _is_backup_filename(f)),
        reverse=True
    )
    backups = []
    for f in files:
        path = os.path.join(BACKUPS_DIR, f)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        backups.append({'filename': f, 'size_human': format_bytes_human(size)})
    return jsonify({"status": "success", "backups": backups})


def restore_database_from(path):
    """Replaces the live database with the contents of the SQLite file at
    `path`, after taking a safety backup of the current one. The file must be
    a healthy Unbinge database. Older backups are brought up to the current
    schema. Returns the safety backup's filename."""
    probe = sqlite3.connect(path)
    try:
        if probe.execute("PRAGMA integrity_check").fetchone()[0] != 'ok':
            raise ValueError("That file is damaged (it failed SQLite's integrity check).")
        tables = {r[0] for r in probe.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    except sqlite3.DatabaseError:
        raise ValueError("That isn't a database file.")
    finally:
        probe.close()
    if TABLE_NAME not in tables and 'release_schedule' not in tables:
        raise ValueError("That database has no shows table - it doesn't look like an Unbinge backup.")

    safety = create_db_backup()
    src = sqlite3.connect(path)
    dest = sqlite3.connect(DB_FILE)
    try:
        with dest:
            src.backup(dest)
    finally:
        src.close()
        dest.close()
    init_db()      # brings an older backup up to the current schema
    try:
        reschedule_drip_job(int(get_setting('drip_hour', '3') or 3), int(get_setting('drip_minute', '0') or 0))
        reschedule_digest_job(get_setting('digest_enabled', '0') == '1', int(get_setting('digest_hour', '8') or 8),
                              int(get_setting('digest_minute', '0') or 0))
        reschedule_weekly_digest_job(get_setting('weekly_digest_enabled', '1') == '1', int(get_setting('weekly_digest_hour', '9') or 9))
    except Exception as e:
        log.warning("Could not reschedule jobs after the restore (restart to pick them up): %s", e)
    log.info("Database restored from %s (safety copy: %s).", os.path.basename(path), os.path.basename(safety))
    return os.path.basename(safety)


@app.route('/api/restore-backup', methods=['POST'])
def api_restore_backup():
    """Restore from a listed backup (filename) or an uploaded .db file."""
    upload = request.files.get('file')
    filename = (request.form.get('filename') or '').strip()
    tmp = None
    try:
        if upload and upload.filename:
            fd, tmp = tempfile.mkstemp(suffix='.db')
            os.close(fd)
            upload.save(tmp)
            path = tmp
        elif filename:
            if filename != os.path.basename(filename) or not _is_backup_filename(filename):
                return jsonify({"status": "error", "message": "That isn't one of the listed backups."}), 400
            path = os.path.join(BACKUPS_DIR, filename)
            if not os.path.isfile(path):
                return jsonify({"status": "error", "message": "That backup no longer exists."}), 404
        else:
            return jsonify({"status": "error", "message": "Pick a backup or choose a file."}), 400
        safety = restore_database_from(path)
        return jsonify({"status": "success", "message": f"Restored. Your previous data was saved as {safety}."})
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        log.error("Restore failed: %s", e)
        return jsonify({"status": "error", "message": f"Restore failed: {e}"}), 500
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)


@app.route('/api/backup-db', methods=['GET'])
def api_backup_db():
    """Downloads a snapshot of the database - dripped_episodes, drip_moves
    (for undo), job history, and every show's configuration all live in
    this one file, so a one-click backup is cheap insurance, especially
    right before a schema migration runs on upgrade.

    Uses sqlite3's own backup API rather than just copying DB_FILE, since
    the live file can have uncommitted WAL data that a plain file copy
    would miss - the backup API produces a complete, consistent snapshot
    regardless of what's mid-transaction at the moment of the request."""
    try:
        path = create_db_backup(destination_dir=tempfile.gettempdir())
        return send_file(path, as_attachment=True, download_name=os.path.basename(path), mimetype='application/x-sqlite3')
    except Exception as e:
        log.error("Database backup failed: %s", e)
        return jsonify({"status": "error", "message": f"Backup failed: {e}"}), 500


@app.route('/api/repair-paths', methods=['POST'])
def api_repair_paths():
    """Manually re-runs path reconciliation (the same check that happens on
    every startup) without needing to restart the container."""
    try:
        repairs = reconcile_show_paths()
        message = f"{len(repairs)} path(s) repaired." if repairs else "All paths already correct."
        return jsonify({"status": "success", "message": message, "repairs": repairs}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/api/drip-now/<int:show_id>', methods=['POST'])
def api_drip_now(show_id):
    """Manually triggers this one show's drip step immediately, ignoring
    its release day, pause state, and same-day gating. Useful for catching
    up a show that missed its scheduled day, or testing without waiting.

    Previously always returned "Drip executed for show" regardless of what
    actually happened - a failed drip, or an id matching no show at all,
    both reported success."""
    try:
        outcome = run_drip_job(force_show_id=show_id)
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

    if outcome['not_found']:
        return jsonify({"status": "error", "message": f"No show with id {show_id}"}), 404

    if outcome['errors']:
        _sid, name, err = outcome['errors'][0]
        return jsonify({"status": "error", "message": f"Drip failed for '{name}': {err}"}), 500

    if outcome['ran']:
        _sid, name, result = outcome['ran'][0]
        return jsonify({"status": "success", "message": result}), 200

    # Reached only if force_show_id matched a row but that row was somehow
    # excluded from both ran/errors, which force mode should never do.
    return jsonify({"status": "error", "message": "Drip did not run for an unknown reason"}), 500


@app.route('/api/return-to-pool/<int:show_id>', methods=['POST'])
def api_return_to_pool(show_id):
    """Sends a show that has finished (is cooling down) straight back to the
    pool without waiting out the cooldown. Still checks that no new episodes
    have appeared in the vault; if some have, the show resumes instead."""
    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT completed_at FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
    if not row:
        return jsonify({"status": "error", "message": f"No show with id {show_id}"}), 404
    if not row['completed_at']:
        return jsonify({"status": "error", "message": "That show hasn't finished yet - it's still dripping."}), 400
    try:
        if get_setting('dry_run', '0') != '1':
            run_auto_queue()          # line up a replacement before it leaves
        outcome = run_drip_job(force_show_id=show_id, skip_cooldown=True)
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    if outcome['errors']:
        return jsonify({"status": "error", "message": f"Failed: {outcome['errors'][0][2]}"}), 500
    msg = outcome['ran'][0][2] if outcome['ran'] else 'Done.'
    return jsonify({"status": "success", "message": msg, "graduated": 'graduated back' in msg})


def build_episode_grid(show_id, show):
    """Assembles the per-episode status grid for the series detail page.

    Combines three sources: what's physically in the vault, what's already
    in Plex, and the dripped/excluded tables - so a season's grid can show,
    per episode, exactly one of: dripped, waiting, excluded, or (if a TVDB
    link exists and reports more episodes than are on disk anywhere)
    missing entirely.

    Returns {season_num: [{'episode', 'status', 'title'}, ...], ...},
    ordered by season, specials (season 0) listed separately if present."""
    with closing(get_db()) as conn:
        dripped = get_dripped_set(conn, show_id)
        excluded = get_excluded_set(conn, show_id)
        dripped_at = {(r['season'], r['episode']): r['dripped_at'] for r in conn.execute(
            f"SELECT season, episode, dripped_at FROM {DRIPPED_TABLE} WHERE show_id = ?", (show_id,)).fetchall()}

    vault_eps = {(e['season'], e['episode']) for e in scan_episode_files(show['vault_path'])}
    plex_eps = {(e['season'], e['episode']) for e in scan_episode_files(show['plex_path'])}
    all_known = vault_eps | plex_eps | dripped | excluded

    # If linked to TVDB, ask what SHOULD exist too, so a genuinely missing
    # episode (never downloaded at all) shows up as its own status rather
    # than just being invisible.
    tvdb_counts = {}
    if show.get('tvdb_id'):
        with closing(get_db()) as tvdb_conn:
            details, err = get_series_details_for_tvdb_id(tvdb_conn, show['tvdb_id'])
        if not err and details:
            tvdb_counts = details.get('season_episode_counts', {})

    for season_num, count in tvdb_counts.items():
        for ep_num in range(1, count + 1):
            all_known.add((season_num, ep_num))

    grid = {}
    for season, episode in sorted(all_known):
        if (season, episode) in excluded:
            status = 'excluded'
        elif (season, episode) in dripped or (season, episode) in plex_eps:
            status = 'dripped'
        elif (season, episode) in vault_eps:
            status = 'waiting'
        else:
            status = 'missing'
        entry = {'episode': episode, 'status': status}
        if status == 'dripped':
            d_on = _date_of(dripped_at.get((season, episode)))
            entry['dripped_on'] = d_on.strftime('%a %-d %b') if d_on else None
        grid.setdefault(season, []).append(entry)

    return grid


@app.route('/show/<int:show_id>')
def show_detail(show_id):
    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
    if not row:
        return "Show not found", 404
    show = dict(row)
    # The inline "show settings" panel needs the same release_days_set shape
    # /edit already builds, so its day checkboxes (and the "drip daily"
    # toggle) can be pre-checked identically on both pages.
    release_days_raw = show.get('release_days') or str(show.get('release_day', '0'))
    show['release_days_set'] = set(parse_release_days(release_days_raw))
    # Same display string the dashboard uses ("mon, wed, fri"), for the
    # hero header's meta line.
    show['release_days_display'] = format_release_days(release_days_raw)

    grid = build_episode_grid(show_id, show)
    seasons_sorted = sorted(grid.keys())

    total_eps = sum(len(v) for v in grid.values())
    dripped_count = sum(1 for eps in grid.values() for e in eps if e['status'] == 'dripped')

    show['target_end'] = parse_target_date(show.get('target_end_date'))
    waiting_count = sum(1 for eps in grid.values() for e in eps if e['status'] == 'waiting')
    show['estimated_end'] = None if (show.get('paused') or show.get('completed_at')) else estimate_end_date(
        waiting_count, show.get('episodes_per_drop', 1), release_days_raw,
        ran_today=(show.get('last_run_date') == today_local().isoformat()),
    )

    return render_template(
        'show_detail.html', show=show, grid=grid, seasons_sorted=seasons_sorted,
        total_eps=total_eps, dripped_count=dripped_count,
        specials_season=SPECIALS_SEASON,
        error=request.args.get('error') if request.args.get('error') in ('duplicate_name', 'invalid_name') else None,
    )


@app.route('/api/queue/<int:show_id>', methods=['GET'])
def api_get_queue(show_id):
    """Queue entries that will fire when this show finishes - for the
    series detail page."""
    return jsonify({"status": "success", "entries": get_queue_for_show(show_id)})


@app.route('/api/queue/<int:show_id>', methods=['POST'])
def api_add_to_queue(show_id):
    """Adds a pool show to this show's succession queue. Either fires the
    moment this show finishes (trigger_type=after_show, the default) or on
    a specific date instead (trigger_type=date) - the two mechanisms asked
    for: 'start after another show has finished' and 'set a date when it
    will start'."""
    show_name = request.form.get('show_name', '').strip()
    trigger_type = request.form.get('trigger_type', 'after_show')
    trigger_date = request.form.get('trigger_date', '').strip() or None
    release_days = request.form.get('release_days', '').strip()
    episodes_per_drop = request.form.get('episodes_per_drop', '1')

    if not show_name:
        return jsonify({"status": "error", "message": "show_name is required"}), 400
    if trigger_type not in ('after_show', 'date'):
        return jsonify({"status": "error", "message": "trigger_type must be after_show or date"}), 400
    if trigger_type == 'date' and not trigger_date:
        return jsonify({"status": "error", "message": "trigger_date is required for a date-triggered entry"}), 400

    try:
        safe_show_path(POOL_DIR, show_name)
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400

    if not find_pool_for(show_name):
        return jsonify({"status": "error", "message": f"'{show_name}' was not found in the pool directory"}), 404

    with closing(get_db()) as conn:
        show_row = conn.execute(f"SELECT release_days, episodes_per_drop FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
        if not show_row:
            return jsonify({"status": "error", "message": "Show not found"}), 404

        # Default to inheriting the anchor show's own schedule, so "queue
        # this up next" doesn't require re-specifying the release day every
        # time for the common case of just continuing the same slot.
        final_release_days = release_days or show_row['release_days'] or '0'
        final_episodes_per_drop = episodes_per_drop or show_row['episodes_per_drop'] or 1

        conn.execute(f"""
            INSERT INTO {QUEUE_TABLE}
                (show_name, trigger_type, trigger_show_id, trigger_date,
                 release_days, episodes_per_drop, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (show_name, trigger_type, show_id if trigger_type == 'after_show' else None,
              trigger_date, final_release_days, final_episodes_per_drop, now_local().isoformat()))
        conn.commit()

    return jsonify({"status": "success", "message": f"'{show_name}' queued."})


@app.route('/api/queue/<int:show_id>/quick', methods=['POST'])
def api_queue_quick(show_id):
    """One-tap queue from a suggestion: start `show_name` when this show
    finishes, on the best day, no form."""
    show_name = (request.form.get('show_name') or (request.get_json(silent=True) or {}).get('show_name') or '').strip()
    if not show_name:
        return jsonify({"status": "error", "message": "show_name is required"}), 400
    try:
        res = queue_successor(show_id, show_name)
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 404 if 'not found' in str(e).lower() else 400
    return jsonify({"status": "success", "entry_id": res['entry_id'], "days_text": res['days_text'],
                    "message": f"'{show_name}' queued - drops {res['days_text']}. {res['reason']}"})


@app.route('/api/queue/entry/<int:entry_id>', methods=['DELETE'])
def api_remove_queue_entry(entry_id):
    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT show_name FROM {QUEUE_TABLE} WHERE id = ?", (entry_id,)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Queue entry not found"}), 404
        conn.execute(f"DELETE FROM {QUEUE_TABLE} WHERE id = ?", (entry_id,))
        conn.commit()
    return jsonify({"status": "success", "message": f"Removed '{row['show_name']}' from the queue."})


@app.route('/api/unmatched-files/<int:show_id>', methods=['GET'])
def api_unmatched_files(show_id):
    """Video files in this show's vault or plex folder that don't match any
    recognized episode pattern - the manual-import gap. Checks both
    locations since a stray file could be sitting in either."""
    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT vault_path, plex_path FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
    if not row:
        return jsonify({"status": "error", "message": "Show not found"}), 404

    vault_unmatched = [{**f, 'location': 'vault'} for f in find_unmatched_files(row['vault_path'])]
    plex_unmatched = [{**f, 'location': 'plex'} for f in find_unmatched_files(row['plex_path'])]
    return jsonify({"status": "success", "files": vault_unmatched + plex_unmatched})


@app.route('/api/manual-match/<int:show_id>', methods=['POST'])
def api_manual_match(show_id):
    """Assigns a season/episode to a file that didn't auto-parse, by
    renaming it to include a standard tag."""
    rel_path = request.form.get('rel_path', '').strip()
    location = request.form.get('location', 'vault')
    season = request.form.get('season', type=int)
    episode = request.form.get('episode', type=int)
    if not rel_path or season is None or episode is None:
        return jsonify({"status": "error", "message": "rel_path, season, and episode are required"}), 400

    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT vault_path, plex_path, show_name FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
    if not row:
        return jsonify({"status": "error", "message": "Show not found"}), 404

    root = row['vault_path'] if location == 'vault' else row['plex_path']
    abs_path = os.path.normpath(os.path.join(root, rel_path))
    # Guard against rel_path escaping the intended root via '..' segments.
    if os.path.commonpath([os.path.abspath(root), os.path.abspath(abs_path)]) != os.path.abspath(root):
        return jsonify({"status": "error", "message": "Invalid file path"}), 400
    if not os.path.isfile(abs_path):
        return jsonify({"status": "error", "message": "File not found"}), 404

    try:
        new_path = manually_match_episode(abs_path, season, episode)
    except (OSError, FileExistsError) as e:
        return jsonify({"status": "error", "message": str(e)}), 400

    with closing(get_db()) as conn:
        log_history(conn, show_id, row['show_name'], 'generic',
                    f"Manually matched '{os.path.basename(abs_path)}' as S{season:02d}E{episode:02d}")
        conn.commit()

    return jsonify({"status": "success", "message": f"Matched as S{season:02d}E{episode:02d}.", "new_path": os.path.basename(new_path)})


@app.route('/api/exclude-episode/<int:show_id>', methods=['POST'])
def api_exclude_episode(show_id):
    season = request.form.get('season', type=int)
    episode = request.form.get('episode', type=int)
    action = request.form.get('action', 'exclude')
    if season is None or episode is None:
        return jsonify({"status": "error", "message": "season and episode are required"}), 400

    with closing(get_db()) as conn:
        row = conn.execute(f"SELECT show_name FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Show not found"}), 404
        if action == 'unexclude':
            unexclude_episode(conn, show_id, season, episode)
            msg = f"S{season:02d}E{episode:02d} will drip normally again."
        else:
            exclude_episode(conn, show_id, season, episode)
            msg = f"S{season:02d}E{episode:02d} will never be dripped."
        conn.commit()

    return jsonify({"status": "success", "message": msg})


@app.route('/edit/<int:show_id>', methods=['GET'])
def render_edit(show_id):
    try:
        with closing(get_db()) as conn:
            row = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()

        if not row:
            return "Show not found", 404

        release_days_raw = safe_get(row, 'release_days', None) or str(safe_get(row, 'release_day', '0'))
        show_data = {
            'id': safe_get(row, 'id', show_id),
            'show_name': safe_get(row, 'show_name', ''),
            'vault_path': safe_get(row, 'vault_path', ''),
            'plex_path': safe_get(row, 'plex_path', ''),
            'release_day': str(safe_get(row, 'release_day', '0')),
            'release_days_set': set(parse_release_days(release_days_raw)),
            'current_season': safe_get(row, 'current_season', 1),
            'current_episode': safe_get(row, 'current_episode', 0),
            'episodes_per_drop': safe_get(row, 'episodes_per_drop', 1),
            'tags': safe_get(row, 'tags', '') or '',
        }

        return render_template(
            'edit.html', show=show_data,
            error=request.args.get('error') if request.args.get('error') in ('duplicate_name', 'invalid_name') else None
        )
    except Exception as e:
        log.error("Edit render failed: %s", e)
        return redirect(url_for('index'))


@app.route('/edit/<int:show_id>', methods=['POST'])
def save_edit(show_id):
    # The exact same settings form (name, paths, release days, season/episode
    # progress, episodes-per-drop, tags) is now embedded both on this show's
    # own /edit page and inline on its /show detail page, so the two no
    # longer disagree about what's editable. `return_to` just says which
    # page sent the submission, so a save made inline on the detail page
    # lands back there instead of bouncing to the dashboard.
    return_to = request.form.get('return_to')
    if return_to not in ('show_detail',):
        return_to = 'index'

    def _error_redirect(error_code):
        if return_to == 'show_detail':
            messages = {
                'invalid_name': "that name isn't valid - it can't contain path separators like \"/\" or \"..\".",
                'duplicate_name': "that name is already used by another show. choose a different one.",
            }
            return redirect(url_for('show_detail', show_id=show_id, error=error_code,
                                     flash=messages.get(error_code, 'could not save changes.'),
                                     flash_kind='error'))
        return redirect(url_for('render_edit', show_id=show_id, error=error_code))

    try:
        show_name = request.form.get('show_name')
        vault_path = request.form.get('vault_path')
        plex_path = request.form.get('plex_path')
        release_days_raw = request.form.getlist('release_days')
        current_season = int(request.form.get('current_season', 1))
        current_episode = int(request.form.get('current_episode', 0))
        episodes_per_drop = int(request.form.get('episodes_per_drop', 1))
        tags_str = ",".join(parse_tags(request.form.get('tags', '')))

        release_day_ints = sorted({int(d) for d in release_days_raw if d != ''}) or [0]
        release_days_str = ",".join(str(d) for d in release_day_ints)

        with closing(get_db()) as conn:
            # promote() has always refused a duplicate name at creation time;
            # this was the one path that could still produce one, by renaming
            # an existing show to match another. Checked explicitly, ahead of
            # the UNIQUE index, so the failure is a clean redirect rather than
            # an unhandled IntegrityError caught by the bare except below.
            try:
                safe_show_path(POOL_DIR, show_name)
            except ValueError:
                log.warning("Rejected edit: '%s' is not a safe show name.", show_name)
                return _error_redirect('invalid_name')

            clash = conn.execute(
                f"SELECT id FROM {TABLE_NAME} WHERE show_name = ? AND id != ?",
                (show_name, show_id)
            ).fetchone()
            if clash:
                log.warning(
                    "Rejected edit: '%s' is already in use by show id %d.",
                    show_name, clash['id']
                )
                return _error_redirect('duplicate_name')

            before = conn.execute(
                f"SELECT vault_path, plex_path, tvdb_id FROM {TABLE_NAME} WHERE id = ?", (show_id,)
            ).fetchone()

            # Only touch the finish-by date when the form actually carried
            # the field - the older /edit page doesn't, and saving it
            # shouldn't wipe a date set from the show's own page.
            if 'target_end_date' in request.form:
                target_iso, plan_mode = normalize_target_plan(
                    request.form.get('target_end_date'), request.form.get('plan_mode'))
                conn.execute(
                    f"UPDATE {TABLE_NAME} SET target_end_date = ?, plan_mode = ? WHERE id = ?",
                    (target_iso, plan_mode, show_id))

            conn.execute(f"""
                UPDATE {TABLE_NAME}
                SET show_name = ?, vault_path = ?, plex_path = ?, release_day = ?, release_days = ?,
                    current_season = ?, current_episode = ?, episodes_per_drop = ?, tags = ?
                WHERE id = ?
            """, (show_name, vault_path, plex_path, release_day_ints[0], release_days_str,
                  current_season, current_episode, episodes_per_drop, tags_str, show_id))
            conn.commit()
        sync_discord_schedule_message_async()
        _new_track = plex_path if sonarr_target_field() == 'plex_path' else vault_path
        if before and sonarr_track_path(before) != _new_track:
            sync_sonarr_path_async(show_id, show_name, before['tvdb_id'], sonarr_track_path(before), _new_track)
    except sqlite3.IntegrityError:
        # Belt and braces: catches a duplicate name even if it somehow slips
        # past the explicit check above (e.g. a race between two edits).
        log.warning("Rejected edit for show %d: name collision at the database level.", show_id)
        return _error_redirect('duplicate_name')
    except Exception as e:
        log.error("Edit save failed: %s", e)
        if return_to == 'show_detail':
            return redirect(url_for('show_detail', show_id=show_id, flash=f'could not save changes: {e}', flash_kind='error'))
        return redirect(url_for('index', flash=f'Could not save changes: {e}', flash_kind='error'))

    if return_to == 'show_detail':
        return redirect(url_for('show_detail', show_id=show_id, flash=f"'{show_name}' updated.", flash_kind='success'))
    return redirect(url_for('index', flash=f"'{show_name}' updated.", flash_kind='success'))


@app.route('/delete/<int:show_id>', methods=['POST'])
def delete_show(show_id):
    """Removing a show from the active drip list returns any files it
    still has (in the vault and/or already in Plex) to the main pool,
    rather than leaving them orphaned."""
    flash_msg, flash_kind = "Show not found.", "error"
    try:
        with closing(get_db()) as conn:
            row = conn.execute(f"SELECT * FROM {TABLE_NAME} WHERE id = ?", (show_id,)).fetchone()
            if row:
                show = dict(row)
                delete_cached_poster(show.get('poster_url'))

                try:
                    dest = safe_show_path(return_pool_dir(show), show['show_name'])
                except ValueError:
                    log.error(
                        "Refusing to delete show %d: stored show_name '%s' does "
                        "not resolve safely under POOL_DIR. Fix the name via "
                        "the Edit page before deleting.",
                        show_id, show['show_name']
                    )
                    return redirect(url_for(
                        'index', flash=f"Could not delete '{show['show_name']}' - invalid stored name. Fix it via Edit first.",
                        flash_kind='error'
                    ))

                # Counted before the move, because afterwards the source
                # directories are gone and there's nothing left to count.
                vault_files = count_files(show['vault_path'])
                plex_files = count_files(show['plex_path'])

                r1 = merge_directory(show['vault_path'], dest)
                r2 = merge_directory(show['plex_path'], dest)
                conflicts = r1['conflicts'] + r2['conflicts']
                problems = r1['failures'] + r2['failures']
                clear_dripped(conn, show_id)
                conn.execute(f"DELETE FROM {TABLE_NAME} WHERE id = ?", (show_id,))

                # Deletions were previously the only destructive action that
                # left no trace at all - a show would simply vanish from the
                # dashboard with nothing in history explaining where it went.
                log_history(
                    conn, show_id, show['show_name'], 'deleted',
                    f"Removed from drip - returned {r1['moved'] + r2['moved']} file(s) to {dest} "
                    f"({vault_files} from vault, {plex_files} from Plex)"
                    + (f", {len(conflicts)} conflict(s) parked" if conflicts else "")
                    + (f", {len(problems)} file(s) LOCKED and left behind" if problems else "")
                )
                conn.commit()
                log.info(
                    "Deleted '%s' - returned %d file(s) to %s.",
                    show['show_name'], vault_files + plex_files, dest
                )
                check_and_advance_queue(trigger_show_id=show_id)
                if not problems:
                    sync_sonarr_path_async(show_id, show['show_name'], show.get('tvdb_id'), sonarr_track_path(show), dest)
                # Names the show and gives a real count, instead of a
                # silent redirect that looked identical whether it worked or
                # not.
                total_files = vault_files + plex_files
                flash_msg = f"'{show['show_name']}' removed - {total_files} file(s) returned to the pool."
                flash_kind = "success"
                if problems:
                    flash_msg += f" {len(problems)} file(s) were locked and left behind."
                    flash_kind = "warning"
        sync_discord_schedule_message_async()
    except Exception as e:
        log.error("Delete failed: %s", e)
        flash_msg, flash_kind = f"Delete failed: {e}", "error"

    return redirect(url_for('index', flash=flash_msg, flash_kind=flash_kind))


if _should_start_background_work():
    reconcile_sonarr_paths_async(delay=60)

if __name__ == '__main__':
    debug_mode = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(host='0.0.0.0', port=5000, debug=debug_mode, threaded=True)
