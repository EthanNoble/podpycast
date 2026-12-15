"""Write ID3 tags (title, show, author, date, track, genre, episode ID, feed URL,
description, artwork) to MP3 files."""
import hashlib
import io
import os
import re
import shutil
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import requests
from mutagen.id3 import (APIC, COMM, ID3, PCST, TALB, TCON, TDES, TDRC, TGID,
                         TIT2, TPE1, TPE2, TRCK, WFED, ID3NoHeaderError)
from PIL import Image

COVER_SIZE = 600
COVER_CACHE = Path('.cache/covers')
TEMP_SUFFIXES = ('.part', '.tagging')   # unfinished files; safe to delete when found


class _TextExtractor(HTMLParser):
    BLOCK_TAGS = {'p', 'br', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK_TAGS:
            self.parts.append('\n')

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(markup):
    if not markup:
        return ''
    parser = _TextExtractor()
    parser.feed(markup)
    text = unescape(''.join(parser.parts)).replace('\xa0', ' ')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n\s*\n+', '\n\n', text)
    return text.strip()


def id3_timestamp(published):
    """ISO-8601 -> ID3v2.4 timestamp (yyyy-MM-ddTHH:mm:ss), or just the date if there is no time.

    Returns None unless the value starts with a full yyyy-MM-dd date.
    """
    if not published:
        return None
    m = re.match(r'(\d{4}-\d{2}-\d{2})(?:T(\d{2}:\d{2}:\d{2}))?', published)
    if not m:
        return None
    return f'{m[1]}T{m[2]}' if m[2] else m[1]


def cover_art(url):
    """Download an image, shrink it to COVER_SIZE and return JPEG bytes. Cached on disk."""
    if not url:
        return None
    COVER_CACHE.mkdir(parents=True, exist_ok=True)
    cached = COVER_CACHE / (hashlib.sha1(url.encode()).hexdigest() + '.jpg')
    if cached.is_file():
        return cached.read_bytes()

    r = requests.get(url, timeout=30)
    r.raise_for_status()
    img = Image.open(io.BytesIO(r.content))
    img.thumbnail((COVER_SIZE, COVER_SIZE), Image.Resampling.LANCZOS)
    if img.mode != 'RGB':
        img = img.convert('RGB')
    buf = io.BytesIO()
    img.save(buf, 'JPEG', quality=88, optimize=True)
    data = buf.getvalue()

    tmp = cached.with_suffix('.part')
    tmp.write_bytes(data)
    tmp.rename(cached)
    return data


def build_tags(episode):
    """ID3 frames for an episode row from db.episode_with_feed()."""
    description = html_to_text(episode['description'])
    summary = (episode['subtitle'] or '').strip() or description
    show = episode['feed_title']
    author = episode['feed_author']

    frames = [
        TIT2(encoding=3, text=episode['title']),
        TCON(encoding=3, text='Podcast'),
        TRCK(encoding=3, text=str(episode['track'])),
        PCST(value=1),
        TGID(encoding=3, text=episode['guid']),
    ]
    if show:
        frames.append(TALB(encoding=3, text=show))
    if author:
        frames += [TPE1(encoding=3, text=author), TPE2(encoding=3, text=author)]
    if (ts := id3_timestamp(episode['published'])):
        frames.append(TDRC(encoding=3, text=ts))
    if summary:
        frames.append(COMM(encoding=3, lang='eng', desc='', text=summary))
    if description:
        frames.append(TDES(encoding=3, text=description))
    if episode['feed_url']:
        frames.append(WFED(url=episode['feed_url']))
    return frames


def read_guid(path):
    """The episode ID (TGID) written into a file by write_tags, or None."""
    try:
        frame = ID3(path).get('TGID')
    except Exception:  # no tags, or not an MP3
        return None
    return str(frame) if frame else None


def write_tags(path, episode):
    """Replace all tags in the MP3 at path with ones built from the episode.

    Artwork is the episode image, falling back to the show image. Returns a
    list of warnings (e.g. artwork that could not be fetched, or a file that is
    not an MP3 and so is left untagged); raises on failures to write the file.

    A .part file is tagged in place (it is a temporary file already). A finished
    file is tagged on a .tagging copy that then replaces it, so an interruption
    can never leave a half-written file under the final name.
    """
    path = Path(path)
    if path.suffix == '.part':
        if Path(path.stem).suffix.lower() != '.mp3':
            return [f'not an MP3, tags not written: {path.name}']
        return _write_tags(path, episode)
    if path.suffix.lower() != '.mp3':
        return [f'not an MP3, tags not written: {path.name}']

    temp = path.with_name(path.name + '.tagging')
    try:
        shutil.copy2(path, temp)
        warnings = _write_tags(temp, episode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return warnings


def _write_tags(path, episode):
    warnings = []
    try:
        tags = ID3(path)
        tags.clear()
    except ID3NoHeaderError:
        tags = ID3()

    for frame in build_tags(episode):
        tags.add(frame)

    for url in (episode['image_url'], episode['feed_image_url']):
        if not url:
            continue
        try:
            art = cover_art(url)
        except (requests.RequestException, OSError) as err:
            warnings.append(f'artwork failed ({err})')
            continue
        tags.add(APIC(encoding=3, mime='image/jpeg', type=3, desc='Cover', data=art))
        break

    # v1=0 drops any old ID3v1 footer; v2.4 supports full UTF-8 text and timestamps.
    tags.save(path, v1=0, v2_version=4)
    return warnings
