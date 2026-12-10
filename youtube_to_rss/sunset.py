# youtube_to_rss/sunset.py
"""
Sunset: per-episode expiry. An episode with a sunset is dropped from the feed
(and its media deleted) a set time after it is *added to the feed*.

Where an episode's sunset comes from (each later layer overrides the earlier):

    1. feed default        feeds.yaml  `sunset: "8h"`            (default: never)
    2. timed-release rule  timed_releases[*].sunset               (if the rule sets it)
    3. CLI                 y2r download <feed> --sunset 8h

The resolved duration is stamped into the episode's .info.json at download
time (key `_y2r_sunset`, seconds), so it travels with held episodes and the
clock starts when update-rss adds the item — i.e. at the release time for
timed releases.

update-rss writes sunset items to <feed>/feed.sunset instead of feed.body,
with a marker carrying the absolute expiry:

    <!-- y2r-expires: 2026-12-11T00:00:05-06:00 -->

feed.rss = header + feed.sunset + feed.body. Expiry only ever scans
feed.sunset, which stays small, so large feed.body files are never read.
It runs from `y2r release` (every minute via y2r-release.timer) and at the
end of every update-rss.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

SUNSET_BODY = "feed.sunset"
FEED_LOCK = "feed.lock"
INFO_KEY = "_y2r_sunset"          # seconds, in .info.json
EXPIRES_MARKER = "y2r-expires:"

_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)([wdhms])")
_UNIT_SECONDS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}


class _Never:
    """Explicit 'never' (distinct from 'not set', which is None)."""
    def __repr__(self) -> str:
        return "never"


NEVER = _Never()


def parse_sunset(raw, where: str = "?"):
    """
    None (key absent) -> None (not set)
    'never' / 'off' / false -> NEVER
    '8h', '90m', '2d', '1d12h', '1w' -> timedelta
    """
    if raw is None:
        return None
    if raw is False:
        return NEVER
    s = re.sub(r"\s+", "", str(raw).strip().lower())
    if s in ("never", "none", "off", "false"):
        return NEVER
    parts = _DURATION_RE.findall(s)
    if not parts or "".join(n + u for n, u in parts) != s:
        raise ValueError(f"{where}: sunset {raw!r} must be like '8h', '90m', '2d', '1d12h' or 'never'")
    seconds = sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)
    if seconds <= 0:
        raise ValueError(f"{where}: sunset {raw!r} must be positive")
    return timedelta(seconds=seconds)


def resolve_sunset(*layers) -> Optional[timedelta]:
    """Later layers override earlier ones; None = layer not set. Returns timedelta or None (never)."""
    result = None
    for layer in layers:
        if layer is not None:
            result = layer
    return result if isinstance(result, timedelta) else None


def describe(td) -> str:
    return str(td) if isinstance(td, timedelta) else "never"


# ----------------------------
# update-rss side
# ----------------------------

def info_sunset(info: dict) -> Optional[timedelta]:
    v = info.get(INFO_KEY)
    try:
        secs = float(v)
    except (TypeError, ValueError):
        return None
    return timedelta(seconds=secs) if secs > 0 else None


def expires_marker_line(expires_at: datetime) -> str:
    return f"    <!-- {EXPIRES_MARKER} {expires_at.isoformat(timespec='seconds')} -->\n"


# ----------------------------
# Expiry
# ----------------------------

_MARKER_RE = re.compile(r"<!--\s*" + re.escape(EXPIRES_MARKER) + r"\s*(\S+)\s*-->")
_ENCLOSURE_RE = re.compile(r'<enclosure\s+url="([^"]+)"')
_TITLE_RE = re.compile(r"<title>(.*?)</title>")


def item_expires_at(item: str) -> Optional[datetime]:
    m = _MARKER_RE.search(item)
    if not m:
        return None
    try:
        dt = datetime.fromisoformat(m.group(1))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.astimezone()


def _item_media_name(item: str) -> Optional[str]:
    m = _ENCLOSURE_RE.search(item)
    if not m:
        return None
    from xml.sax.saxutils import unescape
    return os.path.basename(unquote(urlparse(unescape(m.group(1))).path)) or None


def _split_items(text: str) -> list[tuple[bool, str]]:
    """Split into (is_item, chunk). Items are delimited by '<item>' / '</item>' lines."""
    chunks: list[tuple[bool, str]] = []
    buf: list[str] = []
    in_item = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if not in_item and stripped == "<item>":
            if buf:
                chunks.append((False, "".join(buf)))
            buf, in_item = [line], True
        elif in_item and stripped == "</item>":
            buf.append(line)
            chunks.append((True, "".join(buf)))
            buf, in_item = [], False
        else:
            buf.append(line)
    if buf:
        chunks.append((in_item, "".join(buf)))
    return chunks


def iter_sunset_items(feed_dir: Path):
    """Yield (expires_at or None, title, media_name) for items in feed.sunset."""
    path = feed_dir / SUNSET_BODY
    if not path.exists():
        return
    for is_item, chunk in _split_items(path.read_text(encoding="utf-8")):
        if is_item:
            t = _TITLE_RE.search(chunk)
            yield item_expires_at(chunk), (t.group(1) if t else ""), _item_media_name(chunk)


def expire_items(feed_dir: Path, *, now: Optional[datetime] = None) -> int:
    """
    Drop items in feed.sunset whose expiry has passed and delete their media.
    Caller must hold the feed lock. Items without a readable marker are kept.
    """
    path = feed_dir / SUNSET_BODY
    if not path.exists():
        return 0
    now = now or datetime.now(timezone.utc)
    kept: list[str] = []
    media: list[str] = []
    removed = 0
    for is_item, chunk in _split_items(path.read_text(encoding="utf-8")):
        exp = item_expires_at(chunk) if is_item else None
        if exp is not None and exp <= now:
            removed += 1
            name = _item_media_name(chunk)
            if name:
                media.append(name)
            continue
        kept.append(chunk)
    if not removed:
        return 0

    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(kept), encoding="utf-8")
    os.replace(tmp, path)
    for name in media:
        p = feed_dir / name
        if p.parent == feed_dir and p.is_file():
            p.unlink()
    print(f"[sunset] feed={feed_dir.name} removed={removed}", file=sys.stderr)
    return removed


def expire_feed(document_root: Path, host: str, feed, *, now: Optional[datetime] = None) -> int:
    """Lock the feed, drop expired sunset items, rewrite feed.rss if anything changed."""
    feed_dir = document_root / feed.id
    if not (feed_dir / SUNSET_BODY).exists():
        return 0
    from .locks import exclusive_lock
    from .update_rss import write_rss
    with exclusive_lock(feed_dir / FEED_LOCK):
        removed = expire_items(feed_dir, now=now)
        if removed:
            write_rss(feed_dir, feed.title, host, feed.id, feed.thumburl)
    return removed


# ----------------------------
# CLI
# ----------------------------

def main() -> None:
    import argparse
    from .download import DEFAULT_APP, DEFAULT_FEEDS, load_configs

    ap = argparse.ArgumentParser(description="youtube-to-rss: list / prune sunset episodes")
    ap.add_argument("feed_ids", nargs="*", help="Feed ids (default: all feeds)")
    ap.add_argument("--list", action="store_true", help="List sunset episodes and their expiry instead of pruning")
    ap.add_argument("--app", default=str(DEFAULT_APP))
    ap.add_argument("--feeds", default=str(DEFAULT_FEEDS))
    args = ap.parse_args()

    cfg, feeds = load_configs(Path(args.app), Path(args.feeds))
    ids = args.feed_ids or list(feeds)
    for fid in ids:
        if fid not in feeds:
            raise SystemExit(f"Unknown feed_id: {fid}")

    for fid in ids:
        if args.list:
            for exp, title, _ in iter_sunset_items(cfg.document_root / fid):
                when = exp.astimezone().strftime("%Y-%m-%d %H:%M %Z") if exp else "?"
                print(f"{fid}\t{when}\t{title}")
        else:
            n = expire_feed(cfg.document_root, cfg.host, feeds[fid])
            if n:
                print(f"{fid}\tremoved {n}")


if __name__ == "__main__":
    main()
