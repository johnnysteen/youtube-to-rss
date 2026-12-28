"""Offline checks for the shared catalog: python -m unittest discover -s tests."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

import yaml

from youtube_to_rss import db, download, update_rss


class ConfigTests(unittest.TestCase):
    def test_both_loaders_resolve_paths_relative_to_app_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            app, feeds = root / "app.yaml", root / "feeds.yaml"
            feeds.write_text("feeds: []\n", encoding="utf-8")
            base = ("site: {host: example.org, document_root: /media}\n"
                    "defaults: {numdl: 3, dateafter: 2025-03-25}\n")
            for setting, expected in [
                ("", root / "youtube-to-rss.sqlite3"),
                ("db_path: state/feed.db", root / "state/feed.db"),
                (f"db_path: {root}/custom.db", root / "custom.db"),
            ]:
                app.write_text(base + setting, encoding="utf-8")
                for module in (download, update_rss):
                    with self.subTest(module=module.__name__, setting=setting):
                        cfg, _ = module.load_configs(app, feeds)
                        self.assertEqual(cfg.db_path, expected)
                        self.assertFalse(expected.exists())

    def test_sample_app_is_valid_yaml(self):
        sample = Path(__file__).resolve().parents[1] / "sample_configs/app.yaml"
        self.assertEqual(yaml.safe_load(sample.read_text(encoding="utf-8"))["db_path"],
                         "youtube-to-rss.sqlite3")


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state/catalog.sqlite3"
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)

    def add(self, videoid, day, feed="talks"):
        db.upsert_video(self.conn, videoid, upload_date=day)
        db.add_feed_video(self.conn, feed, videoid)

    def test_reopen_preserves_membership_and_enforces_foreign_keys(self):
        with self.conn:
            self.add("a", "2026-03-04")
            db.add_feed_video(self.conn, "talks", "a")
        with closing(db.connect(self.path)) as other:
            self.assertTrue(db.has_feed_video(other, "talks", "a"))
            self.assertFalse(db.has_feed_video(other, "music", "a"))
            self.assertEqual(db.get_backlog(other, "talks", 3), ["a"])
            with self.assertRaises(sqlite3.IntegrityError):
                db.add_feed_video(other, "talks", "unknown")

    def test_rediscovery_preserves_partial_metadata_and_shared_download(self):
        self.add("a", "20260102")
        db.upsert_video(self.conn, "a", title="It's a talk", videosrc="youtube", duration=15)
        db.add_feed_video(self.conn, "other", "a")
        db.mark_downloaded(self.conn, "a", Path("media/a.mp3"))
        db.upsert_video(self.conn, "a", duration=0)
        db.upsert_video(self.conn, "a")  # ID-only rescan
        row = self.conn.execute(
            "SELECT videosrc, upload_date, title, duration, filepath FROM videos"
        ).fetchone()
        self.assertEqual(row, ("youtube", "2026-01-02", "It's a talk", 0, "media/a.mp3"))
        for feed in ("talks", "other"):
            self.assertTrue(db.has_feed_video(self.conn, feed, "a"))
            self.assertEqual(db.get_backlog(self.conn, feed, 1), [])
            self.assertEqual(db.get_new_videos(self.conn, feed, "20250101"), [])

    def test_backlog_is_oldest_first_with_a_stable_limit(self):
        self.add("c", "2025-03-26")
        self.add("b", "2025-03-26")
        self.add("a", "2025-03-25")
        self.add("x", "2025-01-01", "other")
        self.assertEqual(db.get_backlog(self.conn, "talks", 2), ["a", "b"])
        self.assertEqual(db.get_backlog(self.conn, "talks", 0), [])
        with self.assertRaises(ValueError):
            db.get_backlog(self.conn, "talks", -1)

    def test_new_is_strictly_after_cutoff_and_excludes_deleted(self):
        self.add("old", "20250324")
        self.add("equal", "2025-03-25")
        self.add("next", "20250326")
        self.add("deleted", "2025-03-27")
        self.add("other", "2025-03-28", "music")
        self.conn.execute("UPDATE videos SET deleted = 1 WHERE videoid = 'deleted'")
        db.upsert_video(self.conn, "deleted", title="Still deleted")
        for cutoff in ("20250325", "2025-03-25"):
            self.assertEqual(db.get_new_videos(self.conn, "talks", cutoff), ["next"])
        self.assertEqual(db.get_backlog(self.conn, "talks", 5), ["old", "equal", "next"])
        self.assertTrue(db.has_feed_video(self.conn, "talks", "deleted"))

    def test_id_only_discovery_can_be_enriched_later(self):
        self.add("a", None)
        self.assertEqual(db.get_backlog(self.conn, "talks", 1), ["a"])
        self.assertEqual(db.get_new_videos(self.conn, "talks", "20260101"), [])
        db.upsert_video(self.conn, "a", upload_date="20260102")
        self.assertEqual(db.get_new_videos(self.conn, "talks", "20260101"), ["a"])

    def test_unknown_download_is_not_silently_ignored(self):
        with self.assertRaises(KeyError):
            db.mark_downloaded(self.conn, "unknown", "media/a.mp3")

    def test_discovery_can_roll_back_as_a_unit(self):
        with self.assertRaises(ValueError), self.conn:
            self.add("a", "20260102")
            self.add("b", "20260230")
        self.assertFalse(db.has_feed_video(self.conn, "talks", "a"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM videos").fetchone()[0], 0)
