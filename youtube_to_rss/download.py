# youtube_to_rss/download.py
from __future__ import annotations

import argparse
import sys
import os
import subprocess
import time
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
import shutil
import yaml

from .db import DEFAULT_DB_PATH, resolve_db_path
from .locks import exclusive_lock
from .timed_release import TimedRelease, hold_matching, parse_timed_releases, release_due
from .sunset import INFO_KEY, describe, parse_sunset, resolve_sunset

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]  # .../youtube-to-rss
DEFAULT_APP = REPO_ROOT / "configs" / "app.yaml"
DEFAULT_FEEDS = REPO_ROOT / "configs" / "feeds.yaml"


# ----------------------------
# Config models + loading
# ----------------------------

@dataclass(frozen=True)
class AppConfig:
    host: str
    document_root: Path
    default_numdl: int
    dateafter: str  # YYYYMMDD
    yt_dlp_exe: str
    yt_common_args: list[str]
    yt_extractor_args: str | None
    cookies_file: str | None
    use_cookies_on_fail: bool
    fail_signatures: list[str]
    db_path: Path = DEFAULT_DB_PATH


@dataclass(frozen=True)
class FeedConfig:
    id: str
    title: str
    channelurl: str
    thumburl: str
    timed_releases: tuple[TimedRelease, ...] = ()
    sunset: object = None   # feed default: timedelta, NEVER, or None (unset = never)


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_configs(app_yaml: Path, feeds_yaml: Path) -> tuple[AppConfig, dict[str, FeedConfig]]:
    app = _load_yaml(app_yaml)
    feeds = _load_yaml(feeds_yaml)

    auth = app.get("auth", {}) or {}
    yt = app.get("yt_dlp", {}) or {}

    cfg = AppConfig(
        host=str(app["site"]["host"]).strip().replace("https://", "").replace("http://", ""),
        document_root=Path(app["site"]["document_root"]).expanduser().resolve(),
        default_numdl=int(app["defaults"]["numdl"]),
        dateafter=str(app["defaults"]["dateafter"]).replace("-", ""),
        yt_dlp_exe=str(yt.get("executable", "yt-dlp")),
        yt_common_args=list(yt.get("common_args", [])),
        yt_extractor_args=yt.get("extractor_args"),
        cookies_file=auth.get("cookies_file"),
        use_cookies_on_fail=bool(auth.get("use_cookies_on_fail", False)),
        fail_signatures=list(auth.get("fail_signatures", [])),
        db_path=resolve_db_path(app_yaml, app),
    )

    feed_map: dict[str, FeedConfig] = {}
    for f in (feeds.get("feeds", []) or []):
        fc = FeedConfig(
            id=str(f["id"]),
            title=str(f["title"]),
            channelurl=str(f["channelurl"]),
            thumburl=str(f.get("thumburl", "")),
            timed_releases=parse_timed_releases(f.get("timed_releases"), str(f["id"])),
            sunset=parse_sunset(f.get("sunset"), f"feed {f['id']}"),
        )
        feed_map[fc.id] = fc

    return cfg, feed_map


# ----------------------------
# Subprocess helpers
# ----------------------------

@dataclass
class RunResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    saw_signature: bool = False



def run(
    cmd: list[str],
    cwd: Path,
    *,
    log_path: Path | None = None,
    append: bool = True,
    signatures: Iterable[str] | None = None,
) -> RunResult:
    log = None
    try:
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log = log_path.open("a" if append else "w", encoding="utf-8")

        p = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        assert p.stdout is not None
        # If you want to keep *some* text for error messages, buffer only last N lines:
        tail: list[str] = []
        TAIL_N = 100
        sig_list = list(signatures or [])
        saw_signature = False

        for line in p.stdout:
            #sys.stdout.write(line)
            #sys.stdout.flush()
            if log:
                log.write(line)
                log.flush()

            # Scan every line as it streams (not just the bounded tail below) —
            # a long-running playlist scan with --ignore-errors can print
            # thousands of lines after an early per-item failure, and the tail
            # buffer alone would miss it.
            if sig_list and not saw_signature and looks_auth_related(line, sig_list):
                saw_signature = True

            tail.append(line)
            if len(tail) > TAIL_N:
                tail.pop(0)

        rc = p.wait()

        return RunResult(
            ok=(rc in (0, 101)),        # 101 is "early stop" / partial in yt-dlp-land
            returncode=rc,
            stdout="".join(tail),       # last N lines only (bounded memory)
            stderr="",                  # stderr merged into stdout
            saw_signature=saw_signature,
        )
    finally:
        if log:
            log.close()


def looks_auth_related(text: str, signatures: Iterable[str]) -> bool:
    t = text.lower()
    return any(sig.lower() in t for sig in signatures)

def inbox_has_new_video_json(cwd: Path, run_id: str) -> bool:
    # video info jsons are like <id><run_id>.info.json
    # playlist jsons are like UC...<run_id>.info.json (and have _type=playlist)
    for p in cwd.glob(f"*{run_id}.info.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("_type", "video") != "playlist":
                return True
        except Exception:
            continue
    return False


def yt_dlp_with_cookie_fallback(
    cfg: AppConfig,
    cwd: Path,
    url: str,
    outtmpl: str,
    extra_args: list[str],
    log_path: Path,
    append_log: bool,
    run_id: str
) -> None:
    """
    Run yt-dlp once without cookies, and only retry with cookies if:
      - enabled in config
      - cookies_file is set
      - stderr/stdout looks auth-related per signatures
    """
    cmd = [cfg.yt_dlp_exe, "-o", outtmpl, *cfg.yt_common_args, url]
    if cfg.yt_extractor_args:
        cmd.extend(["--extractor-args", cfg.yt_extractor_args])
    cmd.extend(extra_args)


    mode = "a" if append_log else "w"
    with log_path.open(mode, encoding="utf-8") as f:
        f.write(f"\n===== yt-dlp (no cookies) =====\n")
        f.write("CMD: " + " ".join(cmd) + "\n\n")
        #f.write(r1.stdout)
        #f.write(r1.stderr)
    r1 = run(cmd, cwd=cwd, log_path=log_path, append=True, signatures=cfg.fail_signatures)

    # --ignore-errors makes yt-dlp exit 0/101 even when individual items in the
    # playlist fail (e.g. per-video "HTTP Error 403: Forbidden" on the actual
    # media data). r1.saw_signature is computed line-by-line as output streams,
    # so it still catches an early failure even on a long playlist scan where
    # the bounded stdout tail would no longer contain it.
    clean_exit = r1.returncode in (0, 101)
    fail_detected = r1.saw_signature

    if clean_exit and not fail_detected:
        return

    # Even with non-zero rc, tolerate partial failures if we produced any video
    # .info.json and there's no known-fixable fail signature to retry for.
    if not clean_exit and inbox_has_new_video_json(cwd, run_id) and not fail_detected:
        return

    # Retry with cookies only when appropriate
    if (
        cfg.use_cookies_on_fail
        and cfg.cookies_file
        and fail_detected
    ):
        cmd2 = [cfg.yt_dlp_exe, "--cookies", cfg.cookies_file, "-o", outtmpl, *cfg.yt_common_args, url]
        if cfg.yt_extractor_args:
            cmd2.extend(["--extractor-args", cfg.yt_extractor_args])
        cmd2.extend(extra_args)

        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"\n===== yt-dlp (WITH cookies retry) =====\n")
            f.write("CMD: " + " ".join(cmd2) + "\n\n")
        r2 = run(cmd2, cwd=cwd, log_path=log_path, append=True)

        if r2.ok:
            return

        # With --ignore-errors, rc=1 after cookie retry means only benign errors remain
        if "--ignore-errors" in cmd2 and r2.returncode == 1:
            return

    # With --ignore-errors, tolerate rc=1 even without cookie retry (premieres, etc.)
    if "--ignore-errors" in cmd and r1.returncode == 1:
        return

    # Original run already exited cleanly by yt-dlp's own standard (0/101); the
    # cookie retry above was a best-effort second pass for fail_signature hits.
    # Don't fail the whole cron job over items that remain stubborn.
    if clean_exit:
        return

    raise RuntimeError(f"yt-dlp failed (rc={r1.returncode}). See log: {log_path}")


# ----------------------------
# Download phase
# ----------------------------

def stamp_sunsets(feed: FeedConfig, staging_dir: Path, cli_sunset=None) -> None:
    """
    Resolve each new episode's sunset (feed default -> matching timed-release
    rule -> CLI; later overrides earlier) and stamp it into its .info.json.
    """
    from .timed_release import find_rule
    for info_path in sorted(staging_dir.glob("*.info.json")):
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if info.get("_type", "video") == "playlist":
            continue
        rule = find_rule(feed.timed_releases, info)
        sunset = resolve_sunset(feed.sunset, rule.sunset if rule else None, cli_sunset)
        if sunset is None:
            if INFO_KEY not in info:
                continue
            info.pop(INFO_KEY, None)
        else:
            info[INFO_KEY] = sunset.total_seconds()
        tmp = info_path.with_name(info_path.name + ".tmp")
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.replace(tmp, info_path)
        print(f"[sunset] feed={feed.id} sunset={describe(sunset)} title={info.get('title')!r}",
              file=os.sys.stderr)


def download_feed(cfg: AppConfig, feed: FeedConfig, max_downloads: int | None, override_url: str | None,
                  cli_sunset=None) -> None:
    feed_dir = cfg.document_root / feed.id
    inbox_dir = feed_dir / "inbox" / ".staging"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    # One lock per feed, download phase only
    lock_path = feed_dir / "download.lock"

    # Per-run version token (same idea as your uniqid)
    run_id = str(int(time.time()))

    # Keep your current filename scheme: %(id)s{run_id}.%(ext)s
    outtmpl = f"%(id)s{run_id}.%(ext)s"

    # Log in feed root (like you currently do). Could also put it under inbox/.
    log_path = feed_dir / "download.log"

    channel_url = override_url or feed.channelurl
    numdl = cfg.default_numdl if max_downloads is None else int(max_downloads)

    # Use archive in feed root (stable), but run yt-dlp *inside inbox* so outputs stage there.
    # We override the archive path by replacing "--download-archive archive" with "../archive".
    # If your common_args already include ["--download-archive", "archive"], this rewrites it safely.
    rewritten_common: list[str] = []
    i = 0
    while i < len(cfg.yt_common_args):
        a = cfg.yt_common_args[i]
        if a == "--download-archive" and i + 1 < len(cfg.yt_common_args):
            # point archive to feed root
            rewritten_common.extend(["--download-archive", str(feed_dir / "archive")])
            i += 2
            continue
        rewritten_common.append(a)
        i += 1

    cfg2 = AppConfig(
        host=cfg.host,
        document_root=cfg.document_root,
        default_numdl=cfg.default_numdl,
        dateafter=cfg.dateafter,
        yt_dlp_exe=cfg.yt_dlp_exe,
        yt_common_args=rewritten_common,
        yt_extractor_args=cfg.yt_extractor_args,
        cookies_file=cfg.cookies_file,
        use_cookies_on_fail=cfg.use_cookies_on_fail,
        fail_signatures=cfg.fail_signatures,
        db_path=cfg.db_path,
    )

    with exclusive_lock(lock_path):
        print(f"[download] feed={feed.id} url={channel_url}", file=os.sys.stderr)
        print(f"[download] staging into {inbox_dir}", file=os.sys.stderr)

        # Call 1: "Downloading {numdl} videos..." (skip if numdl == 0)
        if numdl != 0:
            yt_dlp_with_cookie_fallback(
                cfg=cfg2,
                cwd=inbox_dir,
                url=channel_url,
                outtmpl=outtmpl,
                extra_args=["--max-downloads", str(numdl)],
                log_path=log_path,
                append_log=False,
                run_id=run_id
            )

        # Call 2: up to 30 videos after dateafter
        yt_dlp_with_cookie_fallback(
            cfg=cfg2,
            cwd=inbox_dir,
            url=channel_url,
            outtmpl=outtmpl,
            extra_args=[
                "--break-match-filter", f"upload_date>{cfg2.dateafter}",
                "--max-downloads", "30",
            ],
            log_path=log_path,
            append_log=True,
            run_id=run_id
        )

        # Per-episode sunset, stamped into .info.json (travels with held episodes)
        stamp_sunsets(feed, inbox_dir, cli_sunset)

        # Timed releases: matching episodes go to held/ instead of inbox/
        hold_matching(feed.id, feed.timed_releases, inbox_dir, feed_dir / "held")

        # Move media before .info.json so the inbox watcher never sees a JSON without its media
        for p in sorted(inbox_dir.iterdir(), key=lambda p: p.name.endswith(".info.json")):
            target = feed_dir/ "inbox" / p.name
            shutil.move(str(p), str(target))

    # Release anything (from this or earlier runs) whose time has come
    release_due(feed_dir)

# ----------------------------
# CLI
# ----------------------------
def main() -> None:
    from datetime import datetime
    print(f"Started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    ap = argparse.ArgumentParser(description="youtube-to-rss download phase (stages into inbox/)")
    #ap.add_argument("--app", default="configs/app.yaml")
    #ap.add_argument("--feeds", default="configs/feeds.yaml")

    ap.add_argument("feed_id", help="Feed id (directory name under document_root / podcasts/)")
    ap.add_argument("-n", "--max-downloads", type=int, default=None, help="Override numdl for this run")
    ap.add_argument("-v", "--override-url", default=None, help="Override channel URL for this run")

    ap.add_argument("--sunset", default=None,
                    help="Drop this run's episodes from the feed this long after they're added "
                         "(e.g. 8h, 2d, never); overrides feed and timed-release sunsets")
    ap.add_argument("--app", default=str(DEFAULT_APP))
    ap.add_argument("--feeds", default=str(DEFAULT_FEEDS))

    args = ap.parse_args()
    try:
        cli_sunset = parse_sunset(args.sunset, "--sunset")
    except ValueError as e:
        raise SystemExit(str(e))

    print(f"Using app config: {args.app}")
    print(f"Using feeds config: {args.feeds}")
    cfg, feeds = load_configs(Path(args.app), Path(args.feeds))

    feed = feeds.get(args.feed_id)
    if not feed:
        raise SystemExit(f"Unknown feed_id: {args.feed_id}")

    download_feed(cfg, feed, args.max_downloads, args.override_url, cli_sunset)


if __name__ == "__main__":
    main()

