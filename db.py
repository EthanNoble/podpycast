"""SQLite storage for feeds and episodes."""
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS feeds (
    id            INTEGER PRIMARY KEY,
    url           TEXT NOT NULL UNIQUE,
    title         TEXT,
    last_fetched  TEXT
);

CREATE TABLE IF NOT EXISTS episodes (
    id            INTEGER PRIMARY KEY,
    feed_id       INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    guid          TEXT NOT NULL,
    title         TEXT NOT NULL,
    published     TEXT,
    description   TEXT,
    audio_url     TEXT NOT NULL,
    audio_type    TEXT,
    image_url     TEXT,
    file_path     TEXT,
    downloaded_at TEXT,
    UNIQUE (feed_id, guid)
);

CREATE INDEX IF NOT EXISTS idx_episodes_pending
    ON episodes(feed_id) WHERE downloaded_at IS NULL;
"""

# MIGRATIONS[n] upgrades a database from user_version n to n + 1.
MIGRATIONS = [
    SCHEMA_V1,
    """
    ALTER TABLE feeds ADD COLUMN author TEXT;
    ALTER TABLE feeds ADD COLUMN image_url TEXT;
    ALTER TABLE episodes ADD COLUMN subtitle TEXT;
    """,
    """
    ALTER TABLE feeds ADD COLUMN etag TEXT;
    ALTER TABLE feeds ADD COLUMN last_modified TEXT;
    ALTER TABLE feeds ADD COLUMN last_changed TEXT;
    """,
]
SCHEMA_VERSION = len(MIGRATIONS)

EPISODE_FIELDS = ('guid', 'title', 'published', 'subtitle', 'description',
                  'audio_url', 'audio_type', 'image_url')
# Episode fields that end up in a file's tags; a change means re-tagging it.
TAGGED_FIELDS = {'title', 'published', 'subtitle', 'description', 'image_url'}
FEED_FIELDS = ('title', 'author', 'image_url')


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('PRAGMA journal_mode = WAL')
    init_schema(conn)
    return conn


def init_schema(conn):
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    for v in range(version, SCHEMA_VERSION):
        # executescript commits on its own, so wrap each step in an explicit transaction.
        conn.executescript(f'BEGIN; {MIGRATIONS[v]}; PRAGMA user_version = {v + 1}; COMMIT;')


def get_feed(conn, url):
    return conn.execute('SELECT * FROM feeds WHERE url = ?', (url,)).fetchone()


def ensure_feed(conn, url):
    with conn:
        conn.execute('INSERT INTO feeds (url) VALUES (?) ON CONFLICT(url) DO NOTHING', (url,))
    return get_feed(conn, url)


def mark_checked(conn, feed_id):
    """The feed was checked and the server said it has not changed."""
    with conn:
        conn.execute('UPDATE feeds SET last_fetched = ? WHERE id = ?', (now_utc(), feed_id))


def latest_downloaded(conn, feed_id):
    """Release date of the newest downloaded episode in the feed, or None."""
    return conn.execute(
        'SELECT MAX(published) FROM episodes WHERE feed_id = ? AND downloaded_at IS NOT NULL',
        (feed_id,),
    ).fetchone()[0]


def _downloaded_tracks(conn, feed_id):
    rows = conn.execute(
        """SELECT id, downloaded_at,
                  ROW_NUMBER() OVER (ORDER BY published, id) AS track
           FROM episodes WHERE feed_id = ?""",
        (feed_id,),
    ).fetchall()
    return {r['id']: r['track'] for r in rows if r['downloaded_at']}


@dataclass
class RefreshResult:
    inserted: int = 0
    changed: dict = field(default_factory=dict)       # episode id -> set of changed fields
    feed_changed: set = field(default_factory=set)    # changed feed fields
    retag: set = field(default_factory=set)           # downloaded episode ids to re-tag
    audio_moved: list = field(default_factory=list)   # downloaded episodes with a new audio_url


def apply_refresh(conn, feed_id, info, episodes, *, update_feed=True, validators=None):
    """Store a fetched feed in one transaction and work out what changed.

    info: feed-level values (title, author, image_url); ignored unless update_feed.
    episodes: parsed entries; new ones are inserted, existing ones updated only in
      the fields that differ. Download state (file_path, downloaded_at) is never touched.
    validators: (etag, last_modified) to store, or None to leave the stored ones alone.
    """
    result = RefreshResult()
    with conn:
        tracks_before = _downloaded_tracks(conn, feed_id)
        existing = {r['guid']: r for r in conn.execute(
            'SELECT * FROM episodes WHERE feed_id = ?', (feed_id,))}

        seen = set()
        for ep in episodes:
            if ep['guid'] in seen:   # a feed listing the same episode twice
                continue
            seen.add(ep['guid'])
            old = existing.get(ep['guid'])
            if old is None:
                conn.execute(
                    f"""INSERT INTO episodes (feed_id, {', '.join(EPISODE_FIELDS)})
                        VALUES (?, {', '.join('?' * len(EPISODE_FIELDS))})""",
                    (feed_id, *(ep.get(f) for f in EPISODE_FIELDS)),
                )
                result.inserted += 1
                continue
            diff = {f for f in EPISODE_FIELDS if f != 'guid' and ep.get(f) != old[f]}
            if not diff:
                continue
            conn.execute(
                f"UPDATE episodes SET {', '.join(f'{f} = ?' for f in sorted(diff))} WHERE id = ?",
                (*(ep.get(f) for f in sorted(diff)), old['id']),
            )
            result.changed[old['id']] = diff
            if old['downloaded_at']:
                if diff & TAGGED_FIELDS:
                    result.retag.add(old['id'])
                if 'audio_url' in diff:
                    result.audio_moved.append(old['id'])

        feed = conn.execute('SELECT * FROM feeds WHERE id = ?', (feed_id,)).fetchone()
        # last_changed records the last full (non-304) fetch, not that anything differed.
        sets = {'last_fetched': now_utc(), 'last_changed': now_utc()}
        if update_feed:
            # A value missing from the feed keeps the stored one.
            result.feed_changed = {f for f in FEED_FIELDS
                                   if info.get(f) is not None and info.get(f) != feed[f]}
            sets.update({f: info[f] for f in result.feed_changed})
        if validators is not None:
            sets['etag'], sets['last_modified'] = validators
        conn.execute(
            f"UPDATE feeds SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
            (*sets.values(), feed_id),
        )

        tracks_after = _downloaded_tracks(conn, feed_id)
        if result.feed_changed:
            result.retag.update(tracks_after)
        # An episode added or re-dated before a downloaded one shifts its track number.
        result.retag.update(i for i, t in tracks_after.items() if tracks_before.get(i) != t)
    return result


def count_episodes(conn, feed_id=None):
    if feed_id is None:
        return conn.execute('SELECT COUNT(*) FROM episodes').fetchone()[0]
    return conn.execute('SELECT COUNT(*) FROM episodes WHERE feed_id = ?',
                        (feed_id,)).fetchone()[0]


def pending_downloads(conn, limit=None):
    sql = 'SELECT * FROM episodes WHERE downloaded_at IS NULL ORDER BY published DESC, id DESC'
    params = ()
    if limit is not None:
        sql += ' LIMIT ?'
        params = (limit,)
    return conn.execute(sql, params).fetchall()


EPISODE_WITH_FEED = """
    SELECT e.*,
           f.url AS feed_url, f.title AS feed_title,
           f.author AS feed_author, f.image_url AS feed_image_url,
           ROW_NUMBER() OVER (PARTITION BY e.feed_id ORDER BY e.published, e.id) AS track
    FROM episodes e JOIN feeds f ON f.id = e.feed_id
"""


def episode_with_feed(conn, episode_id):
    """An episode plus its feed's metadata and its position by date (track)."""
    return conn.execute(
        f'SELECT * FROM ({EPISODE_WITH_FEED}) WHERE id = ?', (episode_id,)
    ).fetchone()


def downloaded_with_feed(conn):
    return conn.execute(
        f'SELECT * FROM ({EPISODE_WITH_FEED}) WHERE downloaded_at IS NOT NULL ORDER BY published'
    ).fetchall()


def downloaded_episodes(conn):
    return conn.execute(
        'SELECT * FROM episodes WHERE downloaded_at IS NOT NULL ORDER BY published'
    ).fetchall()


def mark_downloaded(conn, episode_id, file_path, when=None):
    with conn:
        conn.execute(
            'UPDATE episodes SET file_path = ?, downloaded_at = ? WHERE id = ?',
            (str(file_path), when or now_utc(), episode_id),
        )


def mark_not_downloaded(conn, episode_id):
    with conn:
        conn.execute(
            'UPDATE episodes SET file_path = NULL, downloaded_at = NULL WHERE id = ?',
            (episode_id,),
        )


def stats(conn):
    return conn.execute(
        """SELECT f.url, f.title, f.last_fetched, f.last_changed,
                  COUNT(e.id) AS total,
                  COUNT(e.downloaded_at) AS downloaded
           FROM feeds f LEFT JOIN episodes e ON e.feed_id = f.id
           GROUP BY f.id ORDER BY f.id"""
    ).fetchall()
