# youtube_to_rss/sunset.py
"""
Sunset: drop episodes from a feed once they are older than a set duration.

A feed in feeds.yaml may carry:

    sunset: "8h"        # e.g. "90m", "8h", "2d", "1d12h", "1w"; default "never"

The clock starts when the episode is *added to the feed* (the update-rss
phase), not when it was uploaded to YouTube. For timed-release episodes that
is the release time, not the download time.

Each <item> written by update-rss carries a marker comment:

    <!-- y2r-added: 2026-12-10T03:00:18-06:00 -->

Older items without the marker fall back to their "Downloaded: ..." line
(written at the same moment, in server-local time).

`expire_feed()` streams feed.body, drops expired items, deletes their media
files from the feed directory and rewrites feed.rss. It runs from `y2r release`
(every minute via y2r-release.timer) and at the end of every update-rss.
The sunset is evaluated against the *current* config, so changing or removing
`sunset` applies to items already in the feed.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

ADDED_MARKER = "y2r-added:"
FEED_LOCK = "feed.lock"

_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([wdhms])", re.I)
_UNIT_SECONDS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_sunset(raw, feed_id: str = "?") -> Optional[timedelta]:
    """'8h' / '1d12h' / '90m' -> timedelta; None / 'never' / '' -> None."""
    if raw is None or raw is False:
        return None
    s = str(raw).strip().lower()
    if s in ("", "never", "none", "off", "false"):
        return None
    compact = re.sub(r"\s+", "", s)
    parts = _DURATION_RE.findall(compact)
    if not parts or "".join(n + u for n, u in parts) != compact:
        raise ValueError(f"feed {feed_id}: sunset {raw!r} must be like '8h', '90m', '2d', '1d12h' or 'never'")
    seconds = sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)
    if seconds <= 0:
        raise ValueError(f"feed {feed_id}: sunset {raw!r} must be positive")
    return timedelta(seconds=seconds)


def added_marker_line(now: Optional[datetime] = None) -> str:
    now = now or datetime.now().astimezone()
    return f"    <!-- {ADDED_MARKER} {now.isoformat(timespec='seconds')} -->\n"


_MARKER_RE = re.compile(r"<!--\s*" + re.escape(ADDED_MARKER) + r"\s*(\S+)\s*-->")
# Legacy: "Downloaded: Thu, 10 Dec 2026 03:00:18AMCST" (time.strftime "%a, %d %b %Y %H:%M:%S%p%Z")
_DOWNLOADED_RE = re.compile(r"Downloaded:\s*\w{3},\s*(\d{1,2} \w{3} \d{4} \d{2}:\d{2}:\d{2})")
_ENCLOSURE_RE = re.compile(r'<enclosure\s+url="([^"]+)"')


def item_added_at(item: str) -> Optional[datetime]:
    m = _MARKER_RE.search(item)
    if m:
        try:
            dt = datetime.fromisoformat(m.group(1))
            return dt if dt.tzinfo else dt.astimezone()
        except ValueError:
            pass
    m = _DOWNLOADED_RE.search(item)
    if m:
        try:
            return datetime.strptime(m.group(1), "%d %b %Y %H:%M:%S").astimezone()
        except ValueError:
            pass
    return None


def _item_media_name(item: str) -> Optional[str]:
    m = _ENCLOSURE_RE.search(item)
    if not m:
        return None
    from xml.sax.saxutils import unescape
    name = os.path.basename(unquote(urlparse(unescape(m.group(1))).path))
    return name or None


def _iter_chunks(body_path: Path):
    """
    Yield (is_item, text) chunks of feed.body without loading it all.
    Items are delimited by lines that are exactly '<item>' / '</item>' (stripped);
    descriptions are XML-escaped, so they can't contain those tags.
    """
    buf: list[str] = []
    in_item = False
    with body_path.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not in_item and stripped == "<item>":
                if buf:
                    yield False, "".join(buf)
                buf = [line]
                in_item = True
            elif in_item and stripped == "</item>":
                buf.append(line)
                yield True, "".join(buf)
                buf = []
                in_item = False
            else:
                buf.append(line)
    if buf:
        yield in_item, "".join(buf)  # unterminated item is kept as-is


def find_expired(body_path: Path, sunset: timedelta, now: datetime) -> list[tuple[datetime, Optional[str]]]:
    """Return (added_at, media_name) for every item past its sunset."""
    out = []
    if not body_path.exists():
        return out
    for is_item, chunk in _iter_chunks(body_path):
        if not is_item:
            continue
        added = item_added_at(chunk)
        if added is not None and added + sunset <= now:
            out.append((added, _item_media_name(chunk)))
    return out


def expire_items(feed_dir: Path, sunset: timedelta, *, now: Optional[datetime] = None,
                 dry_run: bool = False) -> int:
    """
    Remove expired items from feed.body and delete their media.
    Caller must hold the feed lock. Returns number of items removed.
    Items whose add time can't be determined are never expired.
    """
    body_path = feed_dir / "feed.body"
    if not body_path.exists():
        return 0
    now = now or datetime.now(timezone.utc)

    expired = find_expired(body_path, sunset, now)
    if not expired or dry_run:
        return len(expired)

    tmp_path = body_path.with_name(body_path.name + ".sunset.tmp")
    media_to_delete: list[str] = []
    removed = 0
    with tmp_path.open("w", encoding="utf-8") as out:
        for is_item, chunk in _iter_chunks(body_path):
            if is_item:
                added = item_added_at(chunk)
                if added is not None and added + sunset <= now:
                    removed += 1
                    name = _item_media_name(chunk)
                    if name:
                        media_to_delete.append(name)
                    continue
            out.write(chunk)
    os.replace(tmp_path, body_path)

    for name in media_to_delete:
        p = feed_dir / name
        if p.parent == feed_dir and p.is_file():
            p.unlink()
    print(f"[sunset] feed={feed_dir.name} removed={removed} (older than {sunset})", file=sys.stderr)
    return removed


def expire_feed(document_root: Path, host: str, feed, *, now: Optional[datetime] = None,
                dry_run: bool = False) -> int:
    """
    Lock the feed, drop expired items, and rewrite feed.rss if anything changed.
    `feed` needs .id, .title, .thumburl and .sunset (timedelta or None).
    """
    sunset = getattr(feed, "sunset", None)
    if sunset is None:
        return 0
    from .locks import exclusive_lock
    from .update_rss import write_rss
    feed_dir = document_root / feed.id
    if not (feed_dir / "feed.body").exists():
        return 0
    with exclusive_lock(feed_dir / FEED_LOCK):
        removed = expire_items(feed_dir, sunset, now=now, dry_run=dry_run)
        if removed and not dry_run:
            write_rss(feed_dir, feed.title, host, feed.id, feed.thumburl)
    return removed


def main() -> None:
    import argparse
    from .download import DEFAULT_APP, DEFAULT_FEEDS, load_configs

    ap = argparse.ArgumentParser(description="youtube-to-rss: drop episodes past their feed's sunset")
    ap.add_argument("feed_ids", nargs="*", help="Feed ids (default: all feeds with a sunset)")
    ap.add_argument("--dry-run", action="store_true", help="Only report what would be removed")
    ap.add_argument("--app", default=str(DEFAULT_APP))
    ap.add_argument("--feeds", default=str(DEFAULT_FEEDS))
    args = ap.parse_args()

    cfg, feeds = load_configs(Path(args.app), Path(args.feeds))
    for fid in args.feed_ids:
        if fid not in feeds:
            raise SystemExit(f"Unknown feed_id: {fid}")
    ids = args.feed_ids or [fid for fid, f in feeds.items() if f.sunset is not None]

    now = datetime.now(timezone.utc)
    for fid in ids:
        feed = feeds[fid]
        if feed.sunset is None:
            print(f"{fid}\tsunset=never")
            continue
        n = expire_feed(cfg.document_root, cfg.host, feed, now=now, dry_run=args.dry_run)
        verb = "would remove" if args.dry_run else "removed"
        print(f"{fid}\tsunset={feed.sunset}\t{verb} {n}")


if __name__ == "__main__":
    main()
