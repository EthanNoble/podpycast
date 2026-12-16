import argparse
import mimetypes
import os
import re
import signal
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse, unquote

import feedparser as fp
import requests

import db
import tags

FEED_URL = 'https://feeds.simplecast.com/54nAGcIl'
DB_PATH = Path('rss.db')
DOWNLOAD_DIR = Path('downloads')

MIME_TYPES = {
    'audio/mpeg': '.mp3',
}

UNSAFE_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
MAX_NAME_LEN = 150


def normalize_date(value):
    """RFC 822 feed date -> ISO-8601 UTC, so it sorts as text. Unparseable stays as-is."""
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return value


def safe_filename(title, published=None):
    name = UNSAFE_CHARS.sub('', title).strip().rstrip('.')
    name = re.sub(r'\s+', ' ', name) or 'untitled'
    if published and re.match(r'\d{4}-\d{2}-\d{2}', published):
        name = f'{published[:10]} {name}'
    return name[:MAX_NAME_LEN].rstrip()


def extension_for(audio_url, audio_type):
    if audio_type in MIME_TYPES:
        return MIME_TYPES[audio_type]
    ext = Path(unquote(urlparse(audio_url).path)).suffix
    if ext:
        return ext
    return mimetypes.guess_extension(audio_type or '') or None


def candidate_paths(episode, ext):
    """The plain filename, then the one used when two episodes clean to the same name."""
    path = DOWNLOAD_DIR / (safe_filename(episode['title'], episode['published']) + ext)
    guid = re.sub(r'\W', '', episode['guid'])[:8]
    return path, path.with_name(f'{path.stem} [{guid}]{ext}')


def target_path(episode, ext):
    path, alternative = candidate_paths(episode, ext)
    return alternative if path.exists() else path


def existing_download(episode, ext):
    """A finished file for this episode left by a run that stopped before recording it.

    Files are only given their final name once complete and tagged, so a file whose
    embedded episode ID matches is safe to adopt.
    """
    for path in candidate_paths(episode, ext):
        if path.is_file() and tags.read_guid(path) == episode['guid']:
            return path
    return None


def parse_entry(e):
    content = e.get('content')
    description = content[0].value if content else e.get('summary')
    enclosure = e.enclosures[0] if e.get('enclosures') else None
    if enclosure is None:
        return None
    image = e.get('image')
    return {
        'guid': e.get('id') or enclosure.href,
        'title': e.get('title', 'untitled'),
        'published': normalize_date(e.get('published')),
        'subtitle': e.get('subtitle'),
        'description': description,
        'audio_url': enclosure.href,
        'audio_type': enclosure.get('type'),
        'image_url': image.href if image else None,
    }


def fetch_feed(url, etag=None, last_modified=None):
    """GET the feed, asking the server to answer 304 if it has not changed.

    Returns the response, or None when the feed is unchanged.
    """
    headers = {}
    if etag:
        headers['If-None-Match'] = etag
    if last_modified:
        headers['If-Modified-Since'] = last_modified
    r = requests.get(url, headers=headers, timeout=30)
    if r.status_code == 304:
        return None
    r.raise_for_status()
    return r


def refresh(conn, url, force=False, since_latest=False):
    feed = db.ensure_feed(conn, url)
    cutoff = None
    if since_latest:
        cutoff = db.latest_downloaded(conn, feed['id'])
        if cutoff is None:
            print('Nothing downloaded yet, so doing a full refresh')
            since_latest = False
        else:
            print(f'Only looking at episodes released after {cutoff}')

    print(f'Checking RSS feed {url}')
    try:
        if force:
            r = fetch_feed(url)
        else:
            r = fetch_feed(url, feed['etag'], feed['last_modified'])
    except requests.RequestException as err:
        print(f'Failed to fetch feed: {err}', file=sys.stderr)
        return False
    if r is None:
        db.mark_checked(conn, feed['id'])
        print('Feed unchanged since last refresh')
        return True

    parsed = fp.parse(r.content, response_headers=dict(r.headers))
    if parsed.bozo and not parsed.entries:
        print(f'Failed to read feed: {parsed.bozo_exception}', file=sys.stderr)
        return False

    episodes = [ep for ep in map(parse_entry, parsed.entries) if ep]
    in_feed = len(episodes)
    if since_latest:
        episodes = [ep for ep in episodes if ep['published'] and ep['published'] > cutoff]
    info = {
        'title': parsed.feed.get('title'),
        'author': parsed.feed.get('author'),
        'image_url': parsed.feed.get('image', {}).get('href'),
    }
    # A --since-latest run skips older episodes, so it must not record this version
    # of the feed as seen: a later full refresh would get a 304 and miss those changes.
    validators = None if since_latest else (r.headers.get('ETag'), r.headers.get('Last-Modified'))
    result = db.apply_refresh(conn, feed['id'], info, episodes,
                              update_feed=not since_latest, validators=validators)

    considered = f'{len(episodes)} of {in_feed}' if since_latest else str(in_feed)
    print(f'{considered} episodes checked: {result.inserted} new, {len(result.changed)} updated')
    if result.feed_changed:
        print(f'Show details changed: {", ".join(sorted(result.feed_changed))}')
    for episode_id in result.audio_moved:
        e = db.episode_with_feed(conn, episode_id)
        print(f'Audio link changed for downloaded "{e["title"]}"; kept the existing file')
    return retag_episodes(conn, result.retag, 'Re-tagging changed episodes')


def download_episode(conn, episode):
    ext = extension_for(episode['audio_url'], episode['audio_type'])
    if not ext:
        print(f'Skipping "{episode["title"]}": unknown type "{episode["audio_type"]}"')
        return False

    if (found := existing_download(episode, ext)):
        db.mark_downloaded(conn, episode['id'], found)
        print(f'Already downloaded "{found.name}", recorded it')
        return True

    # Order matters for interruptions: download and tag under a .part name, give the
    # file its final name only when it is complete, and record it last. A stop at any
    # point leaves either a .part file (deleted below, or by remove_unfinished() on the
    # next run if the process was killed) or a finished file adopted next run.
    path = target_path(episode, ext)
    part = path.with_name(path.name + '.part')
    try:
        with requests.get(episode['audio_url'], stream=True, timeout=30) as r:
            r.raise_for_status()
            with open(part, 'wb') as f:
                for chunk in r.iter_content(chunk_size=1 << 16):
                    f.write(chunk)
        tag_episode(conn, episode['id'], part)
        part.rename(path)
    except (requests.RequestException, OSError) as err:
        print(f'Failed to download "{episode["title"]}": {err}')
        return False
    finally:
        part.unlink(missing_ok=True)

    db.mark_downloaded(conn, episode['id'], path)
    print(f'Downloaded "{path.name}"')
    return True


def set_release_time(path, published):
    """Give the file its episode's release time as its modification time.

    Some players date local files by this rather than by their tags. Does nothing
    if the release date could not be parsed.
    """
    try:
        ts = datetime.fromisoformat(published).timestamp()
    except (TypeError, ValueError):
        return
    os.utime(path, (ts, ts))


def tag_episode(conn, episode_id, path=None):
    """Write tags and set the file's date; a problem is reported but never fails the download."""
    episode = db.episode_with_feed(conn, episode_id)
    path = path or episode['file_path']
    try:
        warnings = tags.write_tags(path, episode)
    except Exception as err:  # mutagen raises several unrelated types
        print(f'  Tagging failed: {err}')
        return False
    finally:
        try:
            set_release_time(path, episode['published'])
        except OSError as err:
            print(f'  Setting file date failed: {err}')
    for w in warnings:
        print(f'  Tagging warning: {w}')
    return True


def retag_episodes(conn, episode_ids, heading):
    episodes = [e for e in map(lambda i: db.episode_with_feed(conn, i), sorted(episode_ids))
                if e['file_path'] and Path(e['file_path']).is_file()]
    if not episodes:
        return True
    print(f'{heading}:')
    ok = 0
    for e in episodes:
        print(f'  Tagging "{Path(e["file_path"]).name}"')
        ok += tag_episode(conn, e['id'])
    print(f'{ok}/{len(episodes)} tagged')
    return ok == len(episodes)


def retag(conn):
    ids = [e['id'] for e in db.downloaded_episodes(conn)]
    if not ids:
        print('No downloaded files to tag')
        return True
    return retag_episodes(conn, ids, 'Tagging downloaded files')


def remove_unfinished():
    for suffix in tags.TEMP_SUFFIXES:
        for stale in DOWNLOAD_DIR.glob(f'*{suffix}'):
            stale.unlink()
            print(f'Removed unfinished "{stale.name}"')


def download(conn, limit):
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    remove_unfinished()
    pending = db.pending_downloads(conn, limit)
    if not pending:
        print('Nothing to download')
        return True
    ok = 0
    try:
        for episode in pending:
            ok += download_episode(conn, episode)
    except KeyboardInterrupt:
        print('\nInterrupted')
    print(f'{ok}/{len(pending)} downloaded')
    return ok == len(pending)


def status(conn, verify, reset_missing):
    for row in db.stats(conn):
        print(f'{row["title"] or row["url"]}')
        print(f'  last checked: {row["last_fetched"] or "never"}')
        print(f'  last changed: {row["last_changed"] or "unknown"}')
        print(f'  episodes:     {row["total"]}')
        print(f'  downloaded:   {row["downloaded"]}')
        print(f'  pending:      {row["total"] - row["downloaded"]}')

    if not (verify or reset_missing):
        return True
    missing = [e for e in db.downloaded_episodes(conn)
               if not e['file_path'] or not Path(e['file_path']).is_file()]
    for e in missing:
        print(f'  missing file: {e["file_path"]}')
        if reset_missing:
            db.mark_not_downloaded(conn, e['id'])
    if missing and reset_missing:
        print(f'{len(missing)} episodes marked for download again')
    elif not missing:
        print('All downloaded files present')
    return not missing or reset_missing


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    # Closing the terminal (SIGHUP) or `kill` (SIGTERM) stops cleanly, like Ctrl-C.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _interrupt)

    parser = argparse.ArgumentParser(description='Podcast RSS downloader')
    parser.add_argument('--db', type=Path, default=DB_PATH, help='database file')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('refresh', help='fetch the feed if it changed, store new and updated episodes, '
                       'and re-tag affected downloads')
    p.add_argument('--url', default=FEED_URL,
                   help='feed to refresh (default: %(default)s)')
    p.add_argument('--force', action='store_true',
                   help='fetch the feed even if the server says it is unchanged')
    p.add_argument('--since-latest', action='store_true',
                   help='only add or update episodes released after the newest download; '
                        'show details are left unchanged')

    p = sub.add_parser('download', help='download episodes not yet downloaded (all feeds), newest first')
    p.add_argument('--limit', type=int, metavar='N', help='download at most N episodes')

    sub.add_parser('retag', help='rewrite tags on all downloaded files (all feeds)')

    p = sub.add_parser('status', help='show episode counts per feed, optionally checking files')
    p.add_argument('--verify', action='store_true',
                   help='check that downloaded files still exist')
    p.add_argument('--reset-missing', action='store_true',
                   help='mark episodes with missing files for download again (implies --verify)')

    args = parser.parse_args(argv)
    conn = db.connect(args.db)
    try:
        if args.command == 'refresh':
            ok = refresh(conn, args.url, args.force, args.since_latest)
        elif args.command == 'download':
            ok = download(conn, args.limit)
        elif args.command == 'retag':
            remove_unfinished()
            ok = retag(conn)
        else:
            ok = status(conn, args.verify, args.reset_missing)
    except KeyboardInterrupt:
        print('\nInterrupted')
        ok = False
    finally:
        conn.close()
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
