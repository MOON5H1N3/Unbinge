"""Shared fixtures for the Unbinge test suite.

Everything here exists to guarantee one thing: **no test ever touches your real
media or your real database.** Each test gets a throwaway pool, vault, Plex
directory and SQLite file under pytest's `tmp_path`, and the module globals are
monkeypatched to point at them.

Run inside the container:

    docker compose exec unbinge python -m pytest tests/ -v
"""

import os
import sys
from contextlib import closing

# Must be set before `app` is imported. Importing the module executes its
# startup block, which would otherwise start a scheduler, reconcile real paths
# and post to the real Discord webhook.
os.environ['UNBINGE_TESTING'] = '1'
os.environ.setdefault('TZ', 'Europe/London')

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as unbinge  # noqa: E402


class Harness:
    """Convenience wrapper over one isolated Unbinge environment."""

    def __init__(self, tmp_path):
        self.root = tmp_path
        # Mirrors the real docker-compose layout, including the differing
        # depths. The first version used three flat siblings, which made
        # '../x' resolve to the SAME path for both pool and vault - so the
        # "vault path already exists" check fired and the path-traversal
        # tests passed for a reason that doesn't exist in production.
        #   POOL_DIR       = /media/A/TV100                       (depth 3)
        #   VAULT_DIR      = /media/A/unbinge/media/vault         (depth 5)
        #   PLEX_BASE_DIR  = /media/A/unbinge/media/Plex Path     (depth 5)
        self.media = tmp_path / 'media'
        self.pool = self.media / 'A' / 'TV100'
        self.vault = self.media / 'A' / 'unbinge' / 'media' / 'vault'
        self.plex = self.media / 'A' / 'unbinge' / 'media' / 'Plex Path'
        for d in (self.pool, self.vault, self.plex):
            d.mkdir(parents=True, exist_ok=True)

    # -- building fake media ------------------------------------------------

    def make_episode(self, base_dir, name, season, episode, ext='mkv',
                     subdir=None, content=None):
        """Creates one fake episode file with a standard SxxExx tag."""
        target = base_dir if subdir is None else base_dir / subdir
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{name} - S{season:02d}E{episode:02d}.{ext}"
        path.write_text(content if content is not None else f"{name} S{season}E{episode}")
        return path

    def make_show_in_pool(self, name, episodes, subdir='Season 01'):
        """Creates a pool folder with the given [(season, episode), ...]."""
        show_dir = self.pool / name
        show_dir.mkdir(parents=True, exist_ok=True)
        for season, episode in episodes:
            folder = f"Season {season:02d}" if subdir else None
            self.make_episode(show_dir, name, season, episode, subdir=folder)
        return show_dir

    # -- database -----------------------------------------------------------

    def add_show(self, name, release_days='0', episodes_per_drop=1,
                 current_season=1, current_episode=0, paused=0,
                 completed_at=None, last_run_date=None):
        """Inserts a show row pointing at this harness's vault/plex dirs."""
        with closing(unbinge.get_db()) as conn:
            cur = conn.execute(
                f"""INSERT INTO {unbinge.TABLE_NAME}
                    (show_name, vault_path, plex_path, release_day, release_days,
                     current_season, current_episode, episodes_per_drop, paused,
                     completed_at, last_run_date)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, str(self.vault / name), str(self.plex / name),
                 int(release_days.split(',')[0]), release_days,
                 current_season, current_episode, episodes_per_drop, paused,
                 completed_at, last_run_date)
            )
            conn.commit()
            return cur.lastrowid

    def get_show(self, show_id):
        with closing(unbinge.get_db()) as conn:
            row = conn.execute(
                f"SELECT * FROM {unbinge.TABLE_NAME} WHERE id = ?", (show_id,)
            ).fetchone()
        return dict(row) if row else None

    def history_actions(self):
        events, _total = unbinge.load_history(limit=500)
        return [e['action'] for e in events]

    def history_for(self, show_name):
        events, _total = unbinge.load_history(limit=500)
        return [e for e in events if e['show_name'] == show_name]

    # -- assertions ---------------------------------------------------------

    def files_under(self, base_dir):
        """Relative paths of every file under base_dir, sorted."""
        out = []
        for dirpath, _dirs, filenames in os.walk(base_dir):
            for f in filenames:
                out.append(os.path.relpath(os.path.join(dirpath, f), base_dir))
        return sorted(out)

    def episode_tags(self, base_dir):
        """The set of (season, episode) tags present under base_dir."""
        return {(e['season'], e['episode']) for e in unbinge.scan_episode_files(str(base_dir))}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """An isolated Unbinge environment with a fresh database.

    All outbound side effects (Plex refresh, webhooks, Discord sync) are
    stubbed out, so the suite is safe to run against a live container.
    """
    h = Harness(tmp_path)
    unbinge._tvdb_down_until[0] = 0.0
    unbinge.invalidate_scan_cache()

    monkeypatch.setattr(unbinge, 'POOL_DIR', str(h.pool))
    monkeypatch.setattr(unbinge, 'VAULT_DIR', str(h.vault))
    monkeypatch.setattr(unbinge, 'PLEX_BASE_DIR', str(h.plex))
    monkeypatch.setattr(unbinge, 'DB_FILE', str(tmp_path / 'config' / 'test.db'))
    monkeypatch.setattr(unbinge, 'POSTERS_DIR', str(tmp_path / 'config' / 'posters'))
    monkeypatch.setattr(unbinge, 'BACKUPS_DIR', str(tmp_path / 'config' / 'backups'))
    monkeypatch.setattr(unbinge, 'AUTH_PASSWORD', '')
    monkeypatch.setattr(unbinge, 'TVDB_PARALLEL_WORKERS', 1)      # keeps the fakes deterministic
    monkeypatch.setattr(unbinge, 'BACKGROUND_WARMING', False)

    # No network, no Plex, no Discord.
    monkeypatch.setattr(unbinge, 'trigger_plex_refresh', lambda *a, **k: None)
    monkeypatch.setattr(unbinge, 'send_notification', lambda *a, **k: None)
    monkeypatch.setattr(unbinge, 'sync_discord_schedule_message',
                        lambda *a, **k: {'status': 'skipped', 'detail': 'test'})
    monkeypatch.setattr(unbinge, 'sync_discord_schedule_message_async', lambda *a, **k: None)

    # Sonarr's series list is cached for 60s per (url, key); don't let one
    # test's mocked list leak into the next.
    unbinge._SONARR_SERIES_CACHE.update(key=None, at=0, data=None)

    unbinge.init_db()
    return h


@pytest.fixture
def client(harness, monkeypatch):
    """Flask test client bound to the isolated environment."""
    unbinge.app.config['TESTING'] = True
    with unbinge.app.test_client() as c:
        yield c


@pytest.fixture
def drip(harness):
    """Runs one show's drip step and returns the result string."""
    def _run(show_id):
        with closing(unbinge.get_db()) as conn:
            row = conn.execute(
                f"SELECT * FROM {unbinge.TABLE_NAME} WHERE id = ?", (show_id,)
            ).fetchone()
            result = unbinge.process_show_drip(conn, dict(row))
            conn.commit()
        return result
    return _run
