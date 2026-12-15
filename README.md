# podpycast

A small command-line podcast downloader. Keep track of a podcast RSS feed in a
local SQLite database, download episodes as MP3 files and write ID3 tags to them:
title, show, author, date, track number, description and cover art.

## Setup

```sh
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Developed with Python 3.14.

## Usage

```sh
python main.py refresh              # fetch the feed and store new or changed episodes
python main.py download --limit 5   # download the 5 newest episodes not yet downloaded
python main.py status               # show episode counts
```

| Command | What it does |
|---|---|
| `refresh [--url URL] [--force] [--since-latest]` | Fetches the feed (skipped if the server says it has not changed, unless `--force`), adds new episodes and updates changed ones, and re-tags downloaded files whose details changed. `--since-latest` only looks at episodes released after the newest download. |
| `download [--limit N]` | Downloads episodes not yet downloaded, newest first. |
| `retag` | Rewrites the tags on every downloaded file. |
| `status [--verify] [--reset-missing]` | Shows episode counts. `--verify` checks that downloaded files still exist; `--reset-missing` marks episodes whose files are gone for download again. |

All commands accept `--db PATH` before the command name to use a database other than
`rss.db`. Run `python main.py <command> --help` for details.

The default feed is set by `FEED_URL` in `main.py`; pass `--url` to `refresh` to use
another one.

## Files

- `rss.db`: the episode database (created on first run)
- `downloads/`: downloaded episodes, named `YYYY-MM-DD Title.mp3`
- `.cache/covers/`: resized cover art, reused between runs

Downloads are written to a `.part` file and only get their final name once complete
and tagged, so an interrupted run can be safely re-run.

## License

See [LICENSE](LICENSE).
