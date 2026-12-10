# youtube_to_rss/ingest.py
"""
Ingest a local audio file into a feed, through the same pipeline as downloads:
sunset stamping and timed-release holds apply, and the episode enters inbox/
media-first so the watcher picks it up.

    y2r ingest <feed> <audio-file> [--title T] [--description D] [--url U]
                                   [--date YYYY-MM-DD] [--sunset 8h]

The source file is COPIED, never moved: if the episode later sunsets, y2r
deletes its copy in the feed directory, and the original must survive that.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .download import DEFAULT_APP, DEFAULT_FEEDS, AppConfig, FeedConfig, load_configs, stamp_sunsets
from .sunset import parse_sunset
from .timed_release import hold_matching, move_episode, release_due


def _safe_stem(stem: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")
    return s[:60] or "episode"


def _parse_date(raw: str | None) -> str:
    if not raw:
        return datetime.now().strftime("%Y%m%d")
    digits = raw.replace("-", "")
    try:
        datetime.strptime(digits, "%Y%m%d")
    except ValueError:
        raise SystemExit(f"--date {raw!r} must be YYYY-MM-DD or YYYYMMDD") from None
    return digits


def ingest_file(cfg: AppConfig, feed: FeedConfig, src: Path, *, title: str | None = None,
                description: str = "", url: str = "", upload_date: str | None = None,
                cli_sunset=None) -> str:
    """Copy `src` into the feed's pipeline. Returns the episode's filebase."""
    if not src.is_file():
        raise SystemExit(f"Not a file: {src}")

    feed_dir = cfg.document_root / feed.id
    inbox_dir = feed_dir / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    ext = src.suffix.lower() or ".mp3"
    # <stem><unix-time>, like downloads; bump the number until it's unused anywhere in the feed
    stem, n = _safe_stem(src.stem), int(time.time())
    while any(any(d.glob(f"{stem}{n}.*")) for d in (feed_dir, inbox_dir, feed_dir / "held")):
        n += 1
    filebase = f"{stem}{n}"

    info = {
        "id": filebase,
        "title": title or src.stem,
        "description": description,
        "webpage_url": url,
        "upload_date": _parse_date(upload_date),
        "_y2r_ingested_from": str(src.resolve()),
    }

    # Private staging dir on the same filesystem as inbox/, so the final moves
    # are atomic renames and the watcher never sees a half-copied file.
    # (Not inbox/.staging: a concurrent `y2r download` sweeps that.)
    staging = Path(tempfile.mkdtemp(prefix=".ingest-", dir=inbox_dir))
    try:
        # Copy, never move. Contents only: the source's permissions may be
        # private (e.g. 0700), but the web server must be able to read the copy.
        dst = staging / (filebase + ext)
        shutil.copyfile(src, dst)
        dst.chmod(0o644)
        (staging / (filebase + ".info.json")).write_text(json.dumps(info), encoding="utf-8")

        stamp_sunsets(feed, staging, cli_sunset)
        held = hold_matching(feed.id, feed.timed_releases, staging, feed_dir / "held")
        if not held:
            move_episode(staging, inbox_dir, filebase)   # media first, .info.json last
            print(f"[ingest] feed={feed.id} -> inbox: {filebase}{ext}", file=sys.stderr)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    release_due(feed_dir)   # a hold whose time already passed goes out now
    return filebase


def main() -> None:
    ap = argparse.ArgumentParser(description="youtube-to-rss: add a local audio file to a feed (copied, not moved)")
    ap.add_argument("feed_id")
    ap.add_argument("audio", type=Path, help="Audio file to add (left untouched)")
    ap.add_argument("--title", help="Episode title (default: file name)")
    ap.add_argument("--description", default="")
    ap.add_argument("--url", default="", help="Link shown as 'Original video' in the description")
    ap.add_argument("--date", help="Publication date, YYYY-MM-DD (default: today)")
    ap.add_argument("--sunset", default=None,
                    help="e.g. 8h, 2d, never; overrides feed and timed-release sunsets")
    ap.add_argument("--app", default=str(DEFAULT_APP))
    ap.add_argument("--feeds", default=str(DEFAULT_FEEDS))
    args = ap.parse_args()

    try:
        cli_sunset = parse_sunset(args.sunset, "--sunset")
    except ValueError as e:
        raise SystemExit(str(e))

    cfg, feeds = load_configs(Path(args.app), Path(args.feeds))
    feed = feeds.get(args.feed_id)
    if not feed:
        raise SystemExit(f"Unknown feed_id: {args.feed_id}")

    print(ingest_file(cfg, feed, args.audio, title=args.title, description=args.description,
                      url=args.url, upload_date=args.date, cli_sunset=cli_sunset))


if __name__ == "__main__":
    main()
