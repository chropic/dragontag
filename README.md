<div align="center">

# 🐉 dragontag

**Self-hosted music tagger and library organizer for Docker**

[![CI](https://github.com/chropic/dragontag/actions/workflows/ci.yml/badge.svg)](https://github.com/chropic/dragontag/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-blue?logo=python&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)
![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-009688?logo=fastapi&logoColor=white)

Identify, tag, and organize audio automatically; review uncertain matches in the browser.

</div>

---

dragontag identifies every file against **MusicBrainz** (with optional **AcoustID** fingerprinting), writes a complete, casing-exact tag set, embeds cover art from the Cover Art Archive, fetches native timed lyrics from LiriQo with configurable fallbacks, and moves the file into a clean `Artist / Album / 01. Title.flac` structure.

High-confidence matches flow through hands-free. Low-confidence files land in a review queue where you pick the right candidate, resolve conflicts, or fill in missing fields — all from the browser.

---

## Using the web UI

| Page | Use it to |
|---|---|
| **Overview** (`/`) | Drop audio files anywhere on the page to upload and queue tagging, choose files with the picker, or search the library. |
| **Tracks** (`/library`) | Browse, scan, organize, or re-tag a selection. Open the track inspector to edit tags, link an existing album, or protect a track from overwrite. |
| **Library Health** (`/completions`) | Fix lyrics, covers, or genres per track, for the current page, or for all current findings. Complete one eligible missing album or all eligible albums through the configured slskd and normal ingest/Review gates. Refresh snapshot reports after external changes. Duplicate groups can be managed, ignored, or explicitly deleted; tag-problem rows show their paths. |
| **Library Tools** (`/library/tools`) | Run folder reports and targeted helpers. **Tag and artwork helpers** includes TTML repair across all libraries. Cleanup can merge recognized twins and quarantine non-audio leftovers; it never moves or deletes audio. Pruning deletes known junk, quarantines non-audio leftovers from dead folders, and removes empty directories. Audio-bearing orphan discs stay in place. |
| **Import** (`/import`) | Upload FLAC, MP3, WAV, M4A, or MP4 files, or queue a folder visible to the container. The watched drop folder also accepts files automatically when enabled. |
| **Review** (`/queue?view=review`) | Confirm matches, enter tags, resolve conflicts, or prepare a MusicBrainz contribution. Verify returned metadata before applying it locally. |
| **Activity** (`/queue`) | Filter jobs, read logs, stop supported tasks, or requeue eligible ingest jobs. |
| **Change History** (`/changes`) | Inspect recorded changes. Reverting tags and moving a file back are separate actions. |
| **Schedules** (`/schedule`) | Schedule scans, organize, lyric or cover fetches, cleanup, and backups. Cron uses the display timezone. Re-tagging is manual. |
| **Settings and Help** (`/settings`, `/docs`) | Configure tagging, intake, webhooks, and backups; rebuild the library database index without modifying audio files; find task instructions in Help. |

Use **Settings → Library index** when the index needs reconciling with files on
disk. Wait for active jobs to finish and verify every configured library mount
is available. Unreadable audio headers and suspicious file loss stop the
rebuild before it updates the index. After a successful rebuild, refresh the
Library Health snapshot reports.

The sidebar stays visible on desktop; use **Menu** on narrow screens. Running
work stays at the top as you scroll. Queue and completion popups dismiss after
about ten seconds; look in **Activity** for the outcome. Use **Back to top** in
the page footer.
Legacy `/jobs` and `/review` links still open Activity and Review.

---

## Quick start

```bash
git clone https://github.com/chropic/dragontag.git
cd dragontag

# 1. Hash a password for the web UI
mkdir -p secrets config
python -m dragontag.tools.hash_password 'your-password' > secrets/password.txt

# 2. (Optional) AcoustID key for fingerprint fallback
echo 'your-acoustid-key' > secrets/acoustid_key.txt

# 3. Point /library and /drop at your actual paths, then start
$EDITOR docker-compose.yml
docker compose up -d
```

Open **http://localhost:7593** and log in. First boot redirects to `/setup` if no password is configured yet.

> **Building locally** — swap `image:` for `build: .` in `docker-compose.yml`.

---

## Configuration

### Volumes

| Mount | Contents |
|---|---|
| `/library` | Destination root — files land at `Album Artist/Album/[Disc N/]NN. Title.ext` |
| `/drop` | Watched ingest folder — files dropped here are queued automatically |
| `/config` | SQLite DB, `settings.json`, password hash, AcoustID key |
| `/slskd-downloads` | Optional slskd completed-download directory, mounted read-only |
| `/staging` | Optional writable staging directory for qualified album-completion copies |

### Environment variables

| Variable | Purpose |
|---|---|
| `DRAGONTAG_USERNAME` | Web UI login (default `admin`) |
| `DRAGONTAG_PASSWORD_FILE` | Path to argon2-hashed password file (Docker secret recommended) |
| `DRAGONTAG_PASSWORD` | Plain-text password — dev/testing only |
| `DRAGONTAG_SESSION_SECRET_FILE` | Session signing secret; falls back to an ephemeral value |
| `DRAGONTAG_ACOUSTID_KEY_FILE` | Path to AcoustID API key file |
| `DRAGONTAG_LIBRARY_PATH` | Override `/library` mount |
| `DRAGONTAG_DROP_PATH` | Override `/drop` mount |
| `DRAGONTAG_CONFIG_PATH` | Override `/config` mount |
| `DRAGONTAG_ALBUM_COMPLETION_ENABLED` | Enable the opt-in slskd album-completion action (default `false`) |
| `DRAGONTAG_SLSKD_URL` | slskd base URL reachable from the dragontag container |
| `DRAGONTAG_SLSKD_API_KEY_FILE` | Path to the slskd API-key Docker secret |
| `DRAGONTAG_SLSKD_API_KEY` | Plaintext slskd API key if no key file is configured |
| `DRAGONTAG_SLSKD_DOWNLOADS_PATH` | Completed-download mount (normally `/slskd-downloads`) |
| `DRAGONTAG_STAGING_PATH` | Writable staging mount (normally `/staging`) |
| `TZ` | Timezone for displayed timestamps *and* cron schedule interpretation, e.g. `America/New_York`. Locks the Settings UI's timezone field when set — remove it to enable the in-app override instead |

> **Migration note:** Variables were renamed from the `AIO_` prefix to `DRAGONTAG_`. Update your `docker-compose.yml` accordingly.

### Reverse proxy and request security

Direct Docker use accepts the proxy/browser Host header by default. If dragontag
sits behind HTTPS, set `DRAGONTAG_ALLOWED_HOSTS` to the public host (or a
comma-separated allowlist),
`DRAGONTAG_TRUSTED_PROXY_IPS` to the proxy's source IP, and
`DRAGONTAG_SESSION_COOKIE_SECURE=true`. Request and per-upload limits are
configured through `DRAGONTAG_MAX_REQUEST_BYTES` and
`DRAGONTAG_MAX_UPLOAD_BYTES` (both default to 2 GiB).

Settings are saved atomically in `/config/settings.json`. Download or restore
a configuration backup from Settings; a backup contains the database and
configuration, not the audio library. Authenticated API reference:
`/api-docs` and `/openapi.json`.

Album completion targets slskd 0.26.2 and is disabled unless explicitly enabled
and all slskd settings and mounts are present. In Compose, use host paths on
the left side of the volume entries and container paths in
`DRAGONTAG_SLSKD_DOWNLOADS_PATH` and `DRAGONTAG_STAGING_PATH`. The downloads
mount is read-only; staging must be writable by dragontag. The watcher and
library scanner exclude that downloads tree and staging's
`dragontag-album-completion` and `.incomplete` subdirectories, even when those
directories are visible through another bind mount. Other files in the drop
folder are still watched. Only qualified staging copies enter ingest and Review,
with the library folder and release track pinned.
The Library Health "Complete all" action runs eligible releases one at a time;
stopping the batch prevents later releases from starting but leaves the current
album-completion job under its own Activity controls.

---

## How it works

Import and re-tag create durable SQLite jobs. The worker uses existing
MusicBrainz IDs or a metadata search, with optional AcoustID fallback. Album
folders go through release selection together. High-confidence results are
tagged and moved; uncertain matches and conflicts go to Review. Use **Preview
only** on re-tag forms to inspect proposed tags and paths without writing audio.

For destination conflicts, **Skip + Delete** keeps the library copy and
permanently removes the incoming file only after a full-content duplicate check.

### Data-integrity guarantees

- **Atomic tag writes** — every tag write (full re-tag, single-field updates, and revert) is performed on a temp copy in the same directory and then atomically swapped in. A crash mid-write can only ever damage the throwaway temp, never your original audio file. Cover-art sidecars (`cover.jpg`) are written the same way.
- **Verified moves** — a file move confirms the destination's byte count matches the source, catching a silently-truncated write over a flaky network volume.
- **Stalled-task recovery** — a background task with no progress heartbeat for 15 minutes *and* no live worker thread is reaped to `error`, so a hung run can't block future scheduled work while a slow-but-healthy one (say, a long backup) is left alone; bounded network timeouts keep the single worker from hanging in the first place.
- **Honest failure reporting** — if a move has to be rolled back and the rollback itself fails (the original spot is occupied), dragontag reports exactly where the file ended up instead of claiming success, and logs it critically.

---

## Tag reference

dragontag writes a rich, source-traceable tag set — every field comes directly from MusicBrainz or one of its associated services. Nothing is inferred or guessed. The Vorbis Comment field names below are used for FLAC; MP3, WAV, and M4A map these to their native containers (ID3v2.4 frames and `TXXX` for non-standard fields; M4A atoms and `----:com.apple.iTunes:` freeform atoms).

The canonical schema lives in [`schema.py`](dragontag/app/tagging/schema.py).

| Field | What's stored |
|---|---|
| `TITLE` | Track title, exactly as MusicBrainz records it |
| `ARTIST` | Performing artist(s) — one value per artist (native multi-value) |
| `ARTISTS` | Same as `ARTIST`; written separately for players that prefer this field |
| `ARTISTSORT` | Artist sort names from MB (e.g. "Bowie, David") |
| `ALBUM` | Release title |
| `album_artist` | Album-level artist(s) — the name the folder is grouped under |
| `ALBUMARTISTSORT` | Album artist sort names |
| `COMPOSER` · `LYRICIST` · `ARRANGER` · `CONDUCTOR` | From MB recording and work relationships |
| `DATE` | Release date |
| `ORIGINALDATE` · `ORIGINALYEAR` | First release date of the release group (the original year the album came out, not this specific edition) |
| `track` | Track number as `NN/TT`; also written as `TRACKTOTAL` and `TOTALTRACKS` (totals omitted when unknown) |
| `disc` | Disc number as `N/T`; also written as `DISCTOTAL` and `TOTALDISCS` (totals omitted when unknown) |
| `GENRE` | Top community-voted MB tags, filtered for quality |
| `LABEL` · `MEDIA` · `BARCODE` · `ISRC` | Label, format, barcode, and recording ISRC from MB |
| `RELEASECOUNTRY` · `RELEASESTATUS` · `RELEASETYPE` · `SCRIPT` | Release metadata from MB |
| `LYRICS` | Readable lyric text in the format's native lyric field |
| `LYRICS_TTML` | TTML timing document preserving native word/character or line timings |
| `ITUNESADVISORY` | `0` = clean · `1` = explicit (auto-classified from lyrics) |
| `ACOUSTID_ID` | AcoustID fingerprint match, or carried over from a pre-existing tag |
| `MUSICBRAINZ_TRACKID` | MB recording ID — the primary link back to the source |
| `MUSICBRAINZ_RELEASETRACKID` · `_ALBUMID` · `_ALBUMARTISTID` · `_ARTISTID` · `_RELEASEGROUPID` | Full MB provenance trail |
| `TAGGER` | `tagged via dragontag/x.y.z` |

---

## Development

```bash
git clone https://github.com/chropic/dragontag.git
cd dragontag

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# Run tests
pytest -v

# Dev server
DRAGONTAG_LIBRARY_PATH=./library DRAGONTAG_DROP_PATH=./drop \
DRAGONTAG_CONFIG_PATH=./config DRAGONTAG_USERNAME=dev DRAGONTAG_PASSWORD=dev \
uvicorn dragontag.app.main:app --reload --port 7593
```

### Front-end

The UI uses server-rendered Jinja with vendored HTMX, Alpine.js, and fonts.
Rebuild the committed stylesheet after changing template classes or CSS:

```bash
bash frontend/build_css.sh
```

See [the frontend guide](frontend/README.md) for layout and browser checks.

### Database migrations

```bash
# After changing models.py
DRAGONTAG_CONFIG_PATH=./config alembic revision --autogenerate -m "describe change"

# Apply
DRAGONTAG_CONFIG_PATH=./config alembic upgrade head
```

### Code map

- `dragontag/app/main.py` composes FastAPI routes and the HTMX web surface.
- `config.py`, `db.py`, and `models.py` own configuration and persisted state.
- `ingest/` orchestrates queued files; `identify/` resolves metadata;
  `tagging/` renders and writes it; `library/` owns paths, moves, indexing, and
  user-requested maintenance.
- `tasks.py` and `scheduler.py` run tracked background and scheduled work.
- `dragontag/app/web/` and `frontend/` contain templates, vendored assets, and
  stylesheet sources.

For implementation work, start with [`AGENTS.md`](AGENTS.md). Stable data flow
and extension points are documented in
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md); file-safety and correctness
contracts are in [`docs/INVARIANTS.md`](docs/INVARIANTS.md). These guides point
to source symbols and representative tests instead of duplicating exhaustive
inventories.

### Tests

The pytest suite is self-contained and avoids live MusicBrainz, AcoustID, and
lyrics services. Test modules follow the subsystem or regression behavior they
cover, so search `tests/` by the symbol or contract being changed. Run focused
tests while iterating and `pytest -q` before handoff. Representative safety
tests are linked from [`docs/INVARIANTS.md`](docs/INVARIANTS.md).

---

[MIT License](LICENSE)
