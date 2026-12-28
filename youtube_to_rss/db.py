"""SQLite catalog shared by the feeds. Callers own the connection and transaction.

For example, to record a discovery atomically:

    with closing(db.connect(cfg.db_path)) as conn, conn:
        db.upsert_video(conn, videoid, title=title, upload_date=day)
        db.add_feed_video(conn, feed.id, videoid)

Use contextlib.closing to close the connection. The connection context alone
commits on success or rolls back on failure, without closing it.
"""
from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "configs" / "youtube-to-rss.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    videoid     TEXT PRIMARY KEY NOT NULL,
    videosrc    TEXT,
    upload_date TEXT,
    title       TEXT,
    duration    INTEGER,
    filepath    TEXT,
    deleted     INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0, 1))
);
CREATE TABLE IF NOT EXISTS feed_videos (
    feedname TEXT NOT NULL,
    videoid  TEXT NOT NULL REFERENCES videos(videoid),
    PRIMARY KEY (feedname, videoid)
);
CREATE INDEX IF NOT EXISTS pending_by_date ON videos(upload_date, videoid)
    WHERE deleted = 0 AND filepath IS NULL;
"""


def resolve_db_path(app_yaml: Path, app: dict) -> Path:
    """Anchor relative paths to the config, independent of cron's working directory."""
    path = Path(app.get("db_path") or DEFAULT_DB_PATH.name).expanduser()
    return (app_yaml.parent / path).resolve()


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open the catalog and initialize missing tables on first use."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(_SCHEMA)
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _iso_date(value: str) -> str:
    # yt-dlp and download.AppConfig use YYYYMMDD. Store and compare YYYY-MM-DD.
    if len(value) == 8 and value.isdigit():
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return date.fromisoformat(value).isoformat()


def upsert_video(conn: sqlite3.Connection, videoid: str, *, videosrc: str | None = None,
                 upload_date: str | None = None, title: str | None = None,
                 duration: int | None = None) -> None:
    """Refresh known metadata without losing download state on an ID-only rescan."""
    day = _iso_date(upload_date) if upload_date is not None else None
    conn.execute("""
        INSERT INTO videos (videoid, videosrc, upload_date, title, duration)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(videoid) DO UPDATE SET
            videosrc    = COALESCE(excluded.videosrc, videos.videosrc),
            upload_date = COALESCE(excluded.upload_date, videos.upload_date),
            title       = COALESCE(excluded.title, videos.title),
            duration    = COALESCE(excluded.duration, videos.duration)
    """, (videoid, videosrc, day, title, duration))


def add_feed_video(conn: sqlite3.Connection, feedname: str, videoid: str) -> None:
    """Record membership once, even when a playlist is scanned again."""
    conn.execute("""
        INSERT INTO feed_videos (feedname, videoid) VALUES (?, ?)
        ON CONFLICT(feedname, videoid) DO NOTHING
    """, (feedname, videoid))


def has_feed_video(conn: sqlite3.Connection, feedname: str, videoid: str) -> bool:
    """Discovery stops at an ID previously seen in this particular feed."""
    return conn.execute(
        "SELECT 1 FROM feed_videos WHERE feedname = ? AND videoid = ?",
        (feedname, videoid),
    ).fetchone() is not None


# Read the pending index in date order, checking membership by its composite key.
_PENDING = """
    SELECT videoid FROM videos AS v
    WHERE deleted = 0 AND filepath IS NULL
      AND EXISTS (
          SELECT 1 FROM feed_videos AS f
          WHERE f.feedname = ? AND f.videoid = v.videoid
      )
"""


def get_backlog(conn: sqlite3.Connection, feedname: str, limit: int) -> list[str]:
    """Return up to limit pending IDs, oldest first, breaking ties by ID."""
    if limit < 0:  # SQLite treats a negative LIMIT as unbounded.
        raise ValueError("backlog limit must be non-negative")
    rows = conn.execute(_PENDING + " ORDER BY upload_date, videoid LIMIT ?", (feedname, limit))
    return [row[0] for row in rows]


def get_new_videos(conn: sqlite3.Connection, feedname: str, dateafter: str) -> list[str]:
    """Return pending IDs uploaded strictly after the cutoff, in upload order."""
    rows = conn.execute(
        _PENDING + " AND upload_date > ? ORDER BY upload_date, videoid",
        (feedname, _iso_date(dateafter)),
    )
    return [row[0] for row in rows]


def mark_downloaded(conn: sqlite3.Connection, videoid: str, filepath: str | Path) -> None:
    """Record one media path shared by all feeds containing this video."""
    result = conn.execute("UPDATE videos SET filepath = ? WHERE videoid = ?", (str(filepath), videoid))
    if not result.rowcount:
        raise KeyError(videoid)
