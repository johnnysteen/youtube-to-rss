# youtube-to-rss

A small, reliable system for turning YouTube (and similar platforms supported by `yt-dlp`) into podcast-style RSS feeds.

This project is designed for **long-running, unattended use** (cron + systemd), with an emphasis on:
- robustness against partial failures
- not reprocessing old content
- not loading huge RSS files into memory
- tolerating YouTube’s frequent breakage without human babysitting

---

## High-level design

The system is deliberately split into **two phases**:

1. **Download phase** (`y2r download`)
   - Triggered by cron
   - Uses `yt-dlp`
   - Writes audio files and metadata into a per-feed `inbox/`
   - Quiet by default; detailed output goes to log files

2. **RSS update phase** (`y2r update-rss`)
   - Triggered automatically by systemd path watchers
   - Consumes `.info.json` files from `inbox/`
   - Appends new `<item>` entries to the RSS feed without loading the whole file
   - Moves processed files out of the inbox

This separation avoids lock-file hacks and makes failure modes obvious and recoverable.

---

## Directory layout

### Repository
```

youtube-to-rss/
├── youtube_to_rss/        # Python package
├── configs/
│   ├── app.yaml           # Global config (paths, yt-dlp options, etc.)
│   └── feeds.yaml         # Feed definitions
├── env/                   # Python virtualenv (not committed)
├── install-watchers.sh
├── uninstall-watchers.sh
├── status-watchers.sh
├── pyproject.toml
└── README.md

```

### Per-feed media directories (under document root)
```

<document_root>/<feed>/
├── feed.rss
├── feed.body              # RSS item body (append-only)
├── inbox/                 # New downloads waiting to be processed
├── held/                  # Timed-release downloads waiting for their release time
├── processing/            # Temporary working area for update-rss
├── archive                 # yt-dlp download archive
├── download.log
└── cron.log

````

Only files in `inbox/` are considered “new”.

---

## Configuration

### `configs/app.yaml`
Global settings, including:
- document root
- site URL
- yt-dlp executable path (absolute!)
- common yt-dlp arguments
- cookie handling

Example (abridged):

```yaml
db_path: youtube-to-rss.sqlite3

site:
  base_url: https://example.com
  document_root: /media/Tuscany/Library/WebServer/Documents

yt_dlp:
  executable: /usr/local/bin/yt-dlp
  common_args:
    - --restrict-filenames
    - --write-info-json
    - -x
    - -c
    - -i
  extractor_args: youtube:player_client=default,-android_sdkless
````

`db_path` is optional. Both phases resolve relative paths from the directory
containing `app.yaml`, defaulting to `youtube-to-rss.sqlite3` beside it. Keep
this file outside the public document root. Only `db.connect(cfg.db_path)`
creates the catalog. Loading the configuration does not migrate archives or
change the current download and RSS workflows.

> **Important:** Use an absolute path for `yt-dlp`. Cron does not inherit your shell `$PATH`.

---

### `configs/feeds.yaml`

Defines each feed:

```yaml
feeds:
  - id: sensusfidelium
    title: "Sensus Fidelium"
    channel_url: https://www.youtube.com/user/onearmsteve4192/videos
    image_url: https://example.com/image.jpg
```

The `id` must match the directory name under the document root.

### Timed releases

A feed can hold back some downloads and publish them later. Add one or more
`timed_releases` rules to the feed:

```yaml
feeds:
  - id: myfeed1
    title: "My feed"
    channelurl: https://www.youtube.com/@someone/videos
    timed_releases:
      - name: "sunday-sermon"         # optional, shown in logs
        match: "(?i)sermon"           # Python regex (re.search)
        field: "title"                # optional; any .info.json key, default "title"
        release_at: "08:00"           # "HH:MM" or "YYYY-MM-DD HH:MM"
        days: ["sun"]                 # optional weekday filter (mon..sun)
        timezone: "America/Chicago"   # optional; default is system local time
```

How it works:

* After each download run, every new episode is checked against the feed's
  rules in order; the first matching rule wins. Non-matching episodes go to
  `inbox/` as usual.
* Matching episodes (media + `.info.json`) are moved to `<feed>/held/`, with a
  `<file>.hold.json` recording the release time.
* With `release_at: "HH:MM"`, the release time is the **next** occurrence of
  that time (on one of `days`, if given) after the download. With a full date
  and time it's that exact moment; a time already passed releases right away.
* `y2r release` moves due episodes from `held/` into `inbox/`, and the inbox
  watcher adds them to the feed. It runs every minute via `y2r-release.timer`
  and also at the end of each `y2r download`.

Useful commands:

```bash
y2r release --list          # show held episodes and when they'll be released
y2r release --now myfeed1   # release everything held for a feed right now
```

Quote `release_at` values in YAML (`"08:00"`). Unquoted times are handled, but
quoting avoids surprises.

### Sunset

Episodes can be given a sunset: they're dropped from the feed (and their media
deleted) a set time after they're **added to the feed**. The clock doesn't start
at the YouTube upload or the download. For timed-release episodes it starts at
the release time.

An episode's sunset comes from three layers. Each later layer overrides the
earlier ones:

1. Feed default: `sunset:` on the feed (default `never`)
2. Timed-release rule: `sunset:` on the matching rule, if set
3. Command line: `y2r download <feed> --sunset 8h` (applies to that run)

```yaml
feeds:
  - id: myfeed1
    title: "My feed"
    channelurl: https://www.youtube.com/@someone/videos
    sunset: "2d"                  # e.g. "90m", "8h", "2d", "1d12h", "1w", "never"
    timed_releases:
      - match: "(?i)lauds"
        release_at: "03:00"
        sunset: "8h"              # overrides the feed default
      - match: "(?i)special"
        release_at: "12:00"
        sunset: never             # keep these forever
```

How it works:

* At download time the resolved duration is stamped into the episode's
  `.info.json` (`_y2r_sunset`, in seconds), so it travels with held episodes.
* update-rss writes episodes that have a sunset to `<feed>/feed.sunset`
  instead of `feed.body`. Each item carries a `<!-- y2r-expires: ... -->`
  marker with its absolute expiry.
* `feed.rss` is built from the header, then `feed.sunset`, then `feed.body`.
* Expiry only scans `feed.sunset`, which stays small. Large `feed.body` files
  are never read. It runs every minute through `y2r release`
  (`y2r-release.timer`) and after every update-rss.
* The expiry is fixed when the episode is added. Changing the config later
  only affects new downloads.

```bash
y2r sunset --list             # show sunset episodes and when they expire
y2r sunset myfeed1            # prune expired episodes right away
```

### Adding local audio files

`y2r ingest` puts any local audio file into a feed through the same pipeline
as downloads, so timed-release rules and sunsets apply:

```bash
y2r ingest myfeed1 ~/talk.mp3 --title "My talk" \
    [--description "..."] [--url https://...] [--date 2026-12-01] [--sunset 8h]
```

* The file is **copied**, never moved. A sunset deletes the feed's copy and
  leaves your original alone.
* Defaults: title = file name, date = today, sunset = feed or rule config.
  Timed-release rules match on the title (or any `field` from the generated
  `.info.json`).
* It's copied into a private staging directory and then moved into `inbox/`
  audio-first, so the watcher never sees a half-written episode.

Writing to `inbox/` directly also works (audio first, then
`<filebase>.info.json` with at least `title`, both moved in atomically). That
skips timed releases and sunset resolution, though you can still set
`"_y2r_sunset": <seconds>` in the JSON yourself.

---

## Installation

### 1. Create and install the virtualenv

```bash
python3 -m venv env
source env/bin/activate
pip install -e .
```

### 2. Install systemd watchers

```bash
./install-watchers.sh
```

This:

* creates `inbox/` and `processing/` directories
* installs systemd *user* units
* enables linger so they run without login
* enables and starts watchers for all feeds
* enables `y2r-release.timer`, which releases due timed-release episodes every minute

---

## Cron jobs (downloads only)

Cron should **only** run downloads. RSS updates are handled by systemd.

Example:

```cron
*/10 0,4-23 * * * cd /home/pi/youtube-to-rss && /home/pi/youtube-to-rss/env/bin/y2r download random -n 1 >> /media/Tuscany/Library/WebServer/Documents/random/cron.log 2>&1
```

Notes:

* Always `cd` into the repo (or rely on absolute config defaults).
* Output is logged, not printed.
* Partial failures are tolerated.

---

## Runtime behavior and failure policy

* `yt-dlp` return code `101` is treated as non-fatal.
* Playlist items that:

  * are premieres
  * are age-gated
  * require login
    are skipped without failing the run.
* If **any new `.info.json`** is produced, the run is considered successful.
* Cookie fallback is only attempted for global failures.

This matches real-world `yt-dlp` behavior and avoids constant false alarms.

---

## Monitoring and debugging

### View cron logs

```bash
tail -f <document_root>/<feed>/cron.log
```

### View yt-dlp logs

```bash
tail -f <document_root>/<feed>/download.log
```

### View RSS update activity

```bash
journalctl --user -u 'y2r-update@*.service' -f
```

### Check system status

```bash
./status-watchers.sh
```

---

## Development notes

* RSS updates are append-only; large feeds are never fully loaded into memory.
* The code favors explicit behavior over clever abstractions.

---

## License

MIT


