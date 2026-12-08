"""Additional individual library actions.

Most functions operate on one LibraryFolder and run in a daemon thread. A few
explicit maintenance actions span all configured roots. Failures on individual
files are logged without aborting the run.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any

from sqlmodel import select

from ..db import session
from ..models import LibraryFolder, Track
from ..timeutil import now_utc
from . import filelock
from .filters import is_acquisition_input
from .mover import _image_width
from .mover import move as _safe_move
from .mover import move_lyric_sidecar as _move_lyric_sidecar
from .duplicates import DURATION_TOLERANCE_SECONDS, normalize_identity
from .paths import (
    album_fold_key,
    artist_fold_key,
    fold_text,
    primary_artist,
    sanitize_segment,
    strip_edition_suffixes,
    unique_path,
)

log = logging.getLogger(__name__)

# shortcut: skip sidecars over 8 MiB; raise the cap if real library files need it.
_MAX_TTML_SIDECAR_BYTES = 8 * 1024 * 1024


def _track_mutation_blocked(track_id: int, path: Path) -> str | None:
    """Call under path_lock to recheck protection and location before a write."""
    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            return "track_missing"
        if track.path != str(path):
            return "track_changed"
        if track.protected:
            return "protected"
        if not path.is_file():
            return "file_missing"
    return None


# ---------------------------------------------------------------------------
# Fetch lyrics / covers (shared by the route layer and the scheduler)
# ---------------------------------------------------------------------------


def fetch_lyrics_for_track(
    track_id: int, ctx=None, *, only_missing: bool = False,
) -> str:
    """Fetch lyrics without holding the path lock during provider requests."""
    from ..tagging import lyrics_fetcher
    from ..tagging.advisory import is_explicit
    from ..tagging.partial import read_lyrics_bundle, write_lyrics
    from ..config import settings

    cfg = settings()
    upgrade_existing = bool(
        not only_missing and getattr(cfg, "lyrics_upgrade_native", False)
    )
    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            return "track_missing"
        path_str = track.path
        artist, title, album, duration = (
            track.artist, track.title, track.album, track.duration
        )

    path = Path(path_str)
    current_lyrics = current_ttml = None
    existing_bundle = None
    if ctx:
        ctx.check_cancelled()
    _lyrics_phase(ctx, "Checking track and embedded lyrics", item=path.name)
    with filelock.path_lock(path):
        blocked = _track_mutation_blocked(track_id, path)
        if blocked:
            return blocked
        if upgrade_existing or only_missing or cfg.lyrics_skip_existing:
            current_lyrics, current_ttml = read_lyrics_bundle(path)
            has_existing = bool(current_lyrics or current_ttml)
            if upgrade_existing and has_existing:
                can_upgrade = _lyrics_can_upgrade(path, current_lyrics, current_ttml)
                _mark_lyrics_present(track_id, path_str)
                if not can_upgrade:
                    return "already_present"
                existing_bundle = (current_lyrics, current_ttml)
            elif has_existing:
                _mark_lyrics_present(track_id, path_str)
                return "already_present"

    if ctx:
        ctx.check_cancelled()
    _lyrics_phase(
        ctx,
        "Searching for verified native lyric timing"
        if existing_bundle is not None
        else "Searching lyric providers",
        item=f"{artist} — {title}",
    )
    lookup_kwargs = {
        "artist": artist,
        "title": title,
        "album": album,
        "duration": duration,
    }
    if existing_bundle is not None:
        lookup_kwargs["native_only"] = True
    fetched = lyrics_fetcher.fetch_result(**lookup_kwargs)
    if ctx:
        ctx.check_cancelled()
    if not fetched:
        if existing_bundle is not None:
            if ctx:
                ctx.log("No verified native lyric timing found; existing lyrics were kept.")
            return "already_present"
        return "not_found"

    upgrading = existing_bundle is not None
    if upgrading:
        _lyrics_phase(ctx, "Validating native lyric timing", item=path.name)
    if upgrading and not _valid_lyrics_upgrade(fetched, existing_bundle[0]):
        if ctx:
            ctx.log("Native lyric timing was not a valid match; existing lyrics were kept.")
        return "already_present"

    advisory = None if upgrading else (1 if is_explicit(fetched.text) else 0)
    _lyrics_phase(ctx, "Rechecking embedded lyrics before write", item=path.name)
    with filelock.path_lock(path):
        blocked = _track_mutation_blocked(track_id, path)
        if blocked:
            return blocked
        if upgrading:
            current_lyrics, current_ttml = read_lyrics_bundle(path)
            if (
                (current_lyrics, current_ttml) != existing_bundle
                or not _lyrics_can_upgrade(path, current_lyrics, current_ttml)
            ):
                if current_lyrics or current_ttml:
                    _mark_lyrics_present(track_id, path_str)
                if ctx:
                    ctx.log("Lyrics changed during lookup; upgrade skipped.")
                return "already_present"
        elif only_missing or cfg.lyrics_skip_existing:
            current_lyrics, current_ttml = read_lyrics_bundle(path)
            if current_lyrics or current_ttml:
                with session() as s:
                    track = s.get(Track, track_id)
                    if track and track.path == path_str and not track.has_lyrics:
                        track.has_lyrics = True
                        s.add(track)
                        s.commit()
                return "already_present"
        _lyrics_phase(ctx, "Writing lyrics atomically", item=path.name)
        write_lyrics(
            path,
            current_lyrics if upgrading else fetched.text,
            advisory,
            fetched.ttml,
        )

        # Keep the disk write and cache update ordered with other tag edits.
        try:
            with session() as s:
                track = s.get(Track, track_id)
                if track and track.path == path_str:
                    track.has_lyrics = True
                    if not upgrading:
                        track.advisory = advisory
                    s.add(track)
                    s.commit()
        except Exception as e:
            log.exception("fetch-lyrics: DB sync failed for %s (lyrics already written)", path)
            if ctx:
                ctx.log(f"Lyrics were written but their index update failed for {path}: {e}")
    if ctx:
        ctx.log(
            "Existing lyrics upgraded to native timing."
            if upgrading else "Lyrics fetched and embedded."
        )
    return "upgraded" if upgrading else "fetched"


def _lyrics_phase(ctx, message: str, *, item: str | None = None) -> None:
    if ctx is not None and hasattr(ctx, "phase"):
        ctx.phase(message, item=item)


def _mark_lyrics_present(track_id: int, path_str: str) -> None:
    with session() as s:
        track = s.get(Track, track_id)
        if track and track.path == path_str and not track.has_lyrics:
            track.has_lyrics = True
            s.add(track)
            s.commit()


def _lyrics_can_upgrade(
    path: Path, lyrics: str | None, ttml: str | None
) -> bool:
    """Only plain lyrics or confidently line-timed TTML are upgrade targets."""
    from ..tagging.lyrics_format import ttml_has_valid_line_timing
    from ..tagging.partial import has_ambiguous_sylt_timing

    if not lyrics or not lyrics.strip():
        return False
    if has_ambiguous_sylt_timing(path, ttml):
        return False
    return not ttml or not ttml.strip() or ttml_has_valid_line_timing(ttml)


def _valid_lyrics_upgrade(fetched, existing_lyrics: str | None) -> bool:
    from ..tagging.lyrics_format import (
        ttml_has_valid_native_timing,
        ttml_to_plain_text,
    )

    if (
        not isinstance(fetched.text, str)
        or fetched.sync_level not in {"word", "character", "syllable"}
        or not fetched.text.strip()
        or not existing_lyrics
        or " ".join(fetched.text.split()) != " ".join(existing_lyrics.split())
        or not ttml_has_valid_native_timing(fetched.ttml)
    ):
        return False
    return " ".join(ttml_to_plain_text(fetched.ttml).split()) == " ".join(
        fetched.text.split()
    )


def fetch_lyrics_for_folder(folder_id: int, ctx=None) -> dict:
    """Fetch and embed lyrics for all tracks in a folder without re-tagging."""
    from ..tasks import TaskCancelled

    with session() as s:
        tracks = s.exec(select(Track).where(
            Track.library_folder_id == folder_id,
        )).all()
    if ctx:
        ctx.phase(
            "Selecting eligible tracks for lyrics",
            item=f"{len(tracks)} indexed track(s)",
        )
    items = [
        t.id for t in tracks
        if not t.protected and Path(t.path).is_file()
    ]
    if ctx:
        if items:
            ctx.phase(
                "Fetching or upgrading lyrics",
                item=f"{len(items)} eligible track(s)",
            )
        else:
            ctx.phase("No eligible tracks for lyrics")
        ctx.progress(0, len(items))

    fetched_count = 0
    upgraded_count = 0
    skipped_existing = 0
    outcomes: Counter[str] = Counter()
    for i, track_id in enumerate(items, start=1):
        if ctx:
            ctx.check_cancelled()
        try:
            status = fetch_lyrics_for_track(track_id, ctx=ctx)
            outcomes[status] += 1
            if status == "fetched":
                fetched_count += 1
            elif status == "upgraded":
                upgraded_count += 1
            elif status == "already_present":
                skipped_existing += 1
                if ctx:
                    ctx.log("Kept existing lyrics — no eligible upgrade.")
            elif status in {"protected", "track_changed"}:
                if ctx:
                    ctx.log(f"Skipped track — {status.replace('_', ' ')}")
            elif status == "not_found" and ctx:
                ctx.log("No lyrics found.")
            elif status not in {"fetched", "upgraded", "already_present", "not_found"} and ctx:
                ctx.log(f"Skipped track — {status.replace('_', ' ')}")
        except TaskCancelled:
            raise
        except Exception as e:
            outcomes["failed"] += 1
            log.exception("fetch-lyrics: failed for track %s", track_id)
            if ctx:
                ctx.log(f"Failed to fetch lyrics for track {track_id}: {e}")
        if ctx:
            ctx.progress(i, len(items))
    if ctx:
        ctx.log(
            f"Lyrics results: {fetched_count} fetched, {upgraded_count} upgraded, "
            f"{skipped_existing} existing kept, "
            f"{outcomes['not_found']} not found, {outcomes['failed']} failed, "
            f"{sum(outcomes[key] for key in ('protected', 'track_changed', 'track_missing', 'file_missing'))} skipped."
        )
    return {
        "processed": len(items),
        "fetched": fetched_count,
        "upgraded": upgraded_count,
        "skipped_existing": skipped_existing,
    }


def fetch_covers_for_folder(folder_id: int, ctx=None) -> dict:
    """Fetch and embed cover art for tracks that have MusicBrainz album IDs."""
    from ..config import settings
    from ..tagging.coverart import fetch_for_release
    from ..tagging.partial import write_cover
    from .mover import write_cover_jpg

    with session() as s:
        tracks = s.exec(select(Track).where(
            Track.library_folder_id == folder_id,
            Track.mb_album_id.is_not(None),
        )).all()
    if ctx:
        ctx.phase(
            "Selecting tracks eligible for cover-art lookup",
            item=f"{len(tracks)} indexed track(s)",
        )
    items = [
        (t.id, Path(t.path), t.mb_album_id)
        for t in tracks if not t.protected and Path(t.path).exists()
    ]
    if ctx:
        if items:
            ctx.phase(
                "Fetching cover art from the Cover Art Archive",
                item=f"{len(items)} eligible track(s)",
            )
        else:
            ctx.phase("No eligible tracks for cover-art fetching")
        ctx.progress(0, len(items))

    fetched_count = 0
    for i, (track_id, p, mb_album_id) in enumerate(items, start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(items), item=p.name)
        try:
            cover = fetch_for_release(mb_album_id)
            if cover:
                with filelock.path_lock(p):
                    if _track_mutation_blocked(track_id, p):
                        continue
                    write_cover(p, cover.data, cover.mime)
                    with filelock.path_lock(p.parent / "cover.jpg"):
                        write_cover_jpg(
                            p.parent, cover.data,
                            min_overwrite_pixels=settings().cover_min_overwrite_pixels,
                            new_width=cover.width,
                        )
                fetched_count += 1
        except Exception as e:
            log.exception("fetch-covers: failed for %s", p)
            if ctx:
                ctx.log(f"Failed to fetch cover art for {p}: {e}")
        if ctx:
            ctx.progress(i, len(items))
    if ctx:
        ctx.log(f"Covers fetched for {fetched_count}/{len(items)} track(s)")
    return {"processed": len(items), "fetched": fetched_count}


# ---------------------------------------------------------------------------
# Extract embedded cover art
# ---------------------------------------------------------------------------


def extract_embedded_covers(folder_id: int, ctx=None) -> dict:
    """For each track, if no cover.jpg/png exists in its parent folder, write
    one from the embedded picture data."""
    written = 0
    skipped = 0
    errors = 0
    with session() as s:
        tracks = s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
    seen_dirs: set[Path] = set()
    if ctx:
        if tracks:
            ctx.phase("Extracting embedded cover art", item=f"{len(tracks)} track(s)")
        else:
            ctx.phase("No tracks to check for embedded cover art")
        ctx.progress(0, len(tracks))
    for i, t in enumerate(tracks, start=1):
        p = Path(t.path)
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(tracks), item=p.name)
        if t.protected or not p.exists():
            continue
        parent = p.parent
        if parent in seen_dirs:
            continue
        seen_dirs.add(parent)
        target = parent / "cover.jpg"
        if target.exists() or (parent / "cover.png").exists():
            skipped += 1
            continue
        try:
            with filelock.path_lock(p):
                if _track_mutation_blocked(t.id, p):
                    seen_dirs.discard(parent)
                    continue
                with filelock.path_lock(parent / "cover.jpg"):
                    target = parent / "cover.jpg"
                    if target.exists() or (parent / "cover.png").exists():
                        skipped += 1
                        continue
                    data, ext = _read_embedded_picture(p)
                    if not data:
                        continue
                    out = parent / f"cover.{ext}"
                    out.write_bytes(data)
                    written += 1
        except Exception as e:
            errors += 1
            log.debug("extract cover %s: %s", p, e)
            if ctx:
                ctx.log(f"Could not extract cover art from {p}: {e}")
    if ctx:
        ctx.progress(len(tracks), len(tracks))
    summary = {"written": written, "skipped": skipped, "errors": errors}
    log.info("extract_embedded_covers(%d): %s", folder_id, summary)
    if ctx:
        ctx.log(f"Covers written for {written} folder(s), {skipped} already had one, {errors} error(s)")
    return summary


def _read_embedded_picture(path: Path) -> tuple[bytes | None, str]:
    """Return (bytes, ext) of the embedded front-cover, or (None, '')."""
    try:
        from mutagen import File as MFile
        from mutagen.flac import FLAC, Picture
        from mutagen.id3 import ID3, APIC
        from mutagen.mp4 import MP4
    except Exception:
        return None, ""

    f = MFile(str(path))
    if f is None:
        return None, ""

    # FLAC
    if isinstance(f, FLAC):
        for pic in f.pictures:
            mime = (pic.mime or "image/jpeg").lower()
            ext = "png" if "png" in mime else "jpg"
            return pic.data, ext
        # block-encoded
        if f.tags and "metadata_block_picture" in f.tags:
            import base64
            blob = base64.b64decode(f.tags["metadata_block_picture"][0])
            pic = Picture(blob)
            ext = "png" if "png" in (pic.mime or "").lower() else "jpg"
            return pic.data, ext
        return None, ""

    # MP4 / M4A
    if isinstance(f, MP4):
        covr = f.tags.get("covr") if f.tags else None
        if covr:
            data = bytes(covr[0])
            ext = "png" if data[:4] == b"\x89PNG" else "jpg"
            return data, ext
        return None, ""

    # ID3 (mp3/wav)
    try:
        tags = ID3(str(path))
    except Exception:
        return None, ""
    for k, v in tags.items():
        if isinstance(v, APIC):
            ext = "png" if "png" in (v.mime or "").lower() else "jpg"
            return v.data, ext
    return None, ""


# ---------------------------------------------------------------------------
# ReplayGain
# ---------------------------------------------------------------------------


def _find_replaygain_tool() -> str | None:
    """Locate the rsgain/loudgain binary.

    Checks, in order: the configured ``replaygain_tool_path`` setting, the
    system PATH, then common install dirs. Returns the absolute path or None.
    """
    from ..config import settings

    configured = (settings().replaygain_tool_path or "").strip()
    if configured and os.access(configured, os.X_OK):
        return configured

    for name in ("rsgain", "loudgain"):
        found = shutil.which(name)
        if found:
            return found
        for d in ("/usr/bin", "/usr/local/bin"):
            cand = os.path.join(d, name)
            if os.access(cand, os.X_OK):
                return cand
    return None


def recompute_replaygain(folder_id: int, ctx=None) -> dict:
    """Invoke rsgain / loudgain per album folder if available.

    Running per album directory (rather than one process over the whole
    library) keeps album-gain semantics identical while giving real progress.
    """
    from ..ingest.pipeline import is_track_protected

    if ctx:
        ctx.phase("Checking for an installed ReplayGain tool")
    tool = _find_replaygain_tool()
    if not tool:
        if ctx:
            ctx.phase("ReplayGain skipped: no rsgain or loudgain tool is installed")
            ctx.log(
                "Neither rsgain nor loudgain found — install one, or set "
                "'replaygain_tool_path' in Settings — skipping"
            )
        return {"ok": False, "reason": "rsgain/loudgain not found"}
    with session() as s:
        folder = s.get(LibraryFolder, folder_id)
        tracks = (
            s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
            if folder else []
        )
    if not folder:
        if ctx:
            ctx.phase("Library folder not found; ReplayGain has no work to do")
        return {"ok": False, "reason": "Folder not found"}

    if ctx:
        ctx.phase(
            "Collecting existing audio files for ReplayGain",
            item=f"{len(tracks)} indexed track(s)",
        )
    album_dirs: dict[Path, list[tuple[int, Path, bool]]] = {}
    rsgain = "rsgain" in Path(tool).name.lower()
    protected_dirs = {
        parent for track in tracks if track.protected for parent in Path(track.path).parents
    } if rsgain else set()
    for t in tracks:
        p = Path(t.path)
        if p.is_file():
            item = (t.id, p, t.protected)
            album_dirs.setdefault(p.parent, []).append(item)
    if not album_dirs:
        if ctx:
            ctx.phase("No existing album folders need ReplayGain")
        return {"ok": True, "albums": 0, "failed": 0}

    failed = 0
    skipped_protected = 0
    dirs = sorted(album_dirs)
    if ctx:
        ctx.phase("Computing ReplayGain by album folder", item=f"{len(dirs)} album folder(s)")
        ctx.progress(0, len(dirs))
    for i, d in enumerate(dirs, start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(dirs), item=d.name)
        files = album_dirs[d]
        if d in protected_dirs or any(protected for _, _, protected in files):
            skipped_protected += 1
            if ctx:
                ctx.log(f"{d.name}: skipped because it contains a protected track")
            continue
        try:
            with filelock.paths_lock(path for _, path, _ in files) as lock_paths:
                with session() as s:
                    if any(
                        (track := s.get(Track, track_id)) is None
                        or track.path != str(path)
                        or track.protected
                        for track_id, path, _ in files
                    ) or any(is_track_protected(s, path) for path in lock_paths):
                        skipped_protected += 1
                        if ctx:
                            ctx.log(f"{d.name}: skipped because a track became protected or moved")
                        continue
                # Easy mode recurses into files we did not check or lock.
                options = ["custom", "-a", "-s", "i", "-c", "p"] if rsgain else ["-a", "-k"]
                cmd = [tool, *options, *(str(path) for path in lock_paths)]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=60 * 10)
            if r.returncode != 0:
                failed += 1
                if ctx:
                    ctx.log(f"{d.name}: rc={r.returncode} {r.stderr[-200:].strip()}")
        except Exception as e:
            failed += 1
            if ctx:
                ctx.log(f"{d.name}: {e}")
    if ctx:
        ctx.progress(len(dirs), len(dirs))
        ctx.log(
            f"ReplayGain done for {len(dirs) - failed - skipped_protected}/{len(dirs)} album folder(s)"
            + (f"; skipped {skipped_protected} protected album(s)" if skipped_protected else "")
        )
    return {
        "ok": failed == 0,
        "albums": len(dirs),
        "failed": failed,
        "skipped_protected": skipped_protected,
    }


# ---------------------------------------------------------------------------
# Integrity verification
# ---------------------------------------------------------------------------


def verify_integrity(folder_id: int, ctx=None) -> dict:
    """Open every file via mutagen; collect any that fail to load."""
    try:
        from mutagen import File as MFile
    except Exception:
        if ctx:
            ctx.phase("Integrity check unavailable: Mutagen is not installed")
        return {"ok": False, "reason": "mutagen not available"}
    with session() as s:
        tracks = s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
    bad: list[str] = []
    checked = 0
    if ctx:
        if tracks:
            ctx.phase("Checking audio files with Mutagen", item=f"{len(tracks)} track(s)")
        else:
            ctx.phase("No tracks to check for file integrity")
        ctx.progress(0, len(tracks))
    for i, t in enumerate(tracks, start=1):
        p = Path(t.path)
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(tracks), item=p.name)
        if not p.exists():
            bad.append(f"missing: {t.path}")
            continue
        checked += 1
        try:
            f = MFile(str(p))
            if f is None:
                bad.append(f"unreadable: {t.path}")
                continue
            # Force a header read; mutagen lazy-loads info.
            _ = getattr(f, "info", None)
        except Exception as e:
            bad.append(f"{t.path}: {e}")
    if ctx:
        ctx.progress(len(tracks), len(tracks))
    summary = {"checked": checked, "bad": bad[:50], "bad_count": len(bad)}
    log.info("verify_integrity(%d): %s", folder_id, {"checked": checked, "bad_count": len(bad)})
    if ctx:
        for line in bad[:50]:
            ctx.log(line)
        ctx.log(f"Checked {checked} file(s), {len(bad)} problem(s)")
    return summary


def _update_track_path(s, old: str, new: str) -> None:
    t = s.exec(select(Track).where(Track.path == old)).first()
    if t:
        t.path = new
        s.add(t)


# ---------------------------------------------------------------------------
# Missing-track finder
# ---------------------------------------------------------------------------


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _credit_names(credit: Any) -> list[str]:
    if not isinstance(credit, list):
        return []
    return [
        str(item.get("name") or (item.get("artist") or {}).get("name"))
        for item in credit
        if isinstance(item, dict)
        and (item.get("name") or (item.get("artist") or {}).get("name"))
    ]


def _normalize_release_slots(release_id: str, release: dict) -> tuple[list[dict], int, bool]:
    """Keep MusicBrainz medium/track positions distinct from printed numbers."""
    media = release.get("medium-list")
    inventory_complete = isinstance(media, list) and bool(media)
    if isinstance(media, list):
        raw_medium_count = release.get("medium-count")
        if raw_medium_count is not None:
            try:
                declared_medium_count = int(raw_medium_count)
            except (TypeError, ValueError):
                inventory_complete = False
            else:
                if declared_medium_count != len(media):
                    inventory_complete = False
    expected_count = 0
    slots: list[dict] = []
    seen_media: set[int] = set()

    for medium in media if isinstance(media, list) else []:
        if not isinstance(medium, dict):
            inventory_complete = False
            continue
        medium_position = _positive_int(medium.get("position"))
        if medium_position is None or medium_position in seen_media:
            inventory_complete = False
        if medium_position is not None:
            seen_media.add(medium_position)

        track_list = medium.get("track-list")
        if not isinstance(track_list, list):
            track_list = []
            inventory_complete = False
        track_count = _positive_int(medium.get("track-count"))
        if track_count is None:
            track_count = len(track_list)
            inventory_complete = False
        expected_count += track_count
        if len(track_list) != track_count:
            inventory_complete = False

        by_position: dict[int, list[dict]] = {}
        unpositioned: list[dict] = []
        for raw_track in track_list:
            if not isinstance(raw_track, dict):
                inventory_complete = False
                unpositioned.append({
                    "release_mbid": release_id,
                    "medium_position": medium_position,
                    "track_position": None,
                    "printed_track_number": None,
                    "release_track_mbid": None,
                    "recording_mbid": None,
                    "title": None,
                    "credited_artists": [],
                    "duration_ms": None,
                    "status": "uncertain",
                    "reason": "invalid_musicbrainz_track",
                })
                continue
            recording = raw_track.get("recording")
            recording = recording if isinstance(recording, dict) else {}
            position = _positive_int(raw_track.get("position"))
            duration = (
                _positive_int(raw_track.get("length"))
                or _positive_int(recording.get("length"))
            )
            slot = {
                "release_mbid": release_id,
                "medium_position": medium_position,
                "track_position": position,
                "printed_track_number": (
                    str(raw_track["number"]) if raw_track.get("number") is not None else None
                ),
                "release_track_mbid": raw_track.get("id"),
                "recording_mbid": recording.get("id"),
                "title": raw_track.get("title") or recording.get("title"),
                "credited_artists": _credit_names(
                    raw_track.get("artist-credit") or recording.get("artist-credit")
                ),
                "duration_ms": duration,
                "status": "uncertain",
                "reason": None,
            }
            if position is None:
                inventory_complete = False
                unpositioned.append(slot)
            else:
                by_position.setdefault(position, []).append(slot)

        if set(by_position) != set(range(1, track_count + 1)):
            inventory_complete = False
        for position in range(1, track_count + 1):
            at_position = by_position.get(position)
            if not at_position:
                slots.append({
                    "release_mbid": release_id,
                    "medium_position": medium_position,
                    "track_position": position,
                    "printed_track_number": None,
                    "release_track_mbid": None,
                    "recording_mbid": None,
                    "title": None,
                    "credited_artists": [],
                    "duration_ms": None,
                    "status": "uncertain",
                    "reason": "musicbrainz_track_missing",
                })
            else:
                if len(at_position) > 1:
                    inventory_complete = False
                    for slot in at_position:
                        slot["reason"] = "duplicate_musicbrainz_position"
                slots.extend(at_position)
        slots.extend(unpositioned)
        for position, out_of_range in by_position.items():
            if position > track_count:
                inventory_complete = False
                for slot in out_of_range:
                    slot["reason"] = "out_of_range_musicbrainz_position"
                    slots.append(slot)

    if isinstance(media, list) and seen_media != set(range(1, len(media) + 1)):
        inventory_complete = False

    release_track_ids = Counter(
        slot["release_track_mbid"] for slot in slots if slot["release_track_mbid"]
    )
    for slot in slots:
        slot["release_title"] = release.get("title")
        if (
            slot["release_track_mbid"]
            and release_track_ids[slot["release_track_mbid"]] > 1
        ):
            inventory_complete = False
            slot["reason"] = "duplicate_release_track_id"

    slots.sort(key=lambda slot: (
        slot["medium_position"] is None,
        slot["medium_position"] or 0,
        slot["track_position"] is None,
        slot["track_position"] or 0,
    ))
    return slots, expected_count, inventory_complete


def _mark_release_occupancy(
    slots: list[dict],
    local_tracks: list[Track],
    inventory_complete: bool,
    library_root: Path,
) -> list[dict]:
    track_id_counts = Counter(
        slot["release_track_mbid"] for slot in slots if slot["release_track_mbid"]
    )
    expected_by_release_track = {
        slot["release_track_mbid"]: slot
        for slot in slots
        if slot["release_track_mbid"]
        and track_id_counts[slot["release_track_mbid"]] == 1
        and slot["medium_position"]
        and slot["track_position"]
    }
    slots_by_position: dict[tuple[int, int], list[dict]] = {}
    for slot in slots:
        if slot["medium_position"] and slot["track_position"]:
            slots_by_position.setdefault(
                (slot["medium_position"], slot["track_position"]), []
            ).append(slot)
    duplicate_positions = {
        key for key, values in slots_by_position.items() if len(values) != 1
    }
    local_by_position: dict[tuple[int, int], list[Track]] = {}
    local_by_release_track: dict[str, list[Track]] = {}
    unlocated_local = False
    conflicting_positions: set[tuple[int, int]] = set()
    global_uncertainty = False
    unavailable_paths: set[str] = set()
    try:
        resolved_root = library_root.resolve(strict=True)
    except (OSError, RuntimeError):
        resolved_root = None
        global_uncertainty = True
    single_medium = (
        len({slot["medium_position"] for slot in slots if slot["medium_position"]}) == 1
    )

    for track in local_tracks:
        # An absent indexed file or an unnumbered file may account for a slot
        # that the stale index cannot currently place.
        try:
            local_path = Path(track.path).resolve(strict=True)
            if (
                resolved_root is None
                or not local_path.is_relative_to(resolved_root)
                or not local_path.is_file()
            ):
                global_uncertainty = True
                unavailable_paths.add(track.path)
        except (OSError, RuntimeError):
            global_uncertainty = True
            unavailable_paths.add(track.path)

        release_track_id = track.mb_release_track_id
        id_slot = expected_by_release_track.get(release_track_id) if release_track_id else None
        disc = (
            _positive_int(track.disc_num)
            if track.disc_num is not None
            else (1 if single_medium else None)
        )
        track_number = _positive_int(track.track_num)
        if (
            (track.disc_num is not None and disc is None)
            or (track.track_num is not None and track_number is None)
        ):
            global_uncertainty = True
            if id_slot is not None:
                conflicting_positions.add((
                    id_slot["medium_position"], id_slot["track_position"]
                ))
        position = (disc, track_number) if disc and track_number else None
        if release_track_id:
            if id_slot is None:
                global_uncertainty = True
                if position is not None:
                    conflicting_positions.add(position)
            else:
                id_position = (
                    id_slot["medium_position"], id_slot["track_position"]
                )
                local_by_release_track.setdefault(release_track_id, []).append(track)
                if position is not None and position != id_position:
                    conflicting_positions.update((position, id_position))
                    global_uncertainty = True
        if position is not None:
            if position not in slots_by_position:
                global_uncertainty = True
            else:
                local_by_position.setdefault(position, []).append(track)
        elif id_slot is None:
            unlocated_local = True

    for slot in slots:
        key = (slot["medium_position"], slot["track_position"])
        if (
            slot["reason"] in {
                "duplicate_musicbrainz_position", "duplicate_release_track_id",
                "out_of_range_musicbrainz_position",
            }
            or key in duplicate_positions
            or slot["medium_position"] is None
            or slot["track_position"] is None
        ):
            slot.update(status="uncertain", reason=slot["reason"] or "invalid_release_slot")
            continue

        evidence = list(local_by_position.get(key, []))
        if slot["release_track_mbid"]:
            evidence.extend(local_by_release_track.get(slot["release_track_mbid"], []))
        evidence = list({track.id or track.path: track for track in evidence}.values())

        contradictions = key in conflicting_positions
        expected_recording = slot["recording_mbid"]
        for track in evidence:
            if track.path in unavailable_paths:
                contradictions = True
            if (
                expected_recording and track.mb_track_id
                and track.mb_track_id != expected_recording
            ):
                contradictions = True
        if evidence:
            if contradictions:
                slot.update(status="uncertain", reason="local_slot_conflict")
            else:
                slot.update(status="occupied", reason="indexed_slot_match")
        elif not inventory_complete:
            slot.update(status="uncertain", reason="incomplete_musicbrainz_inventory")
        elif global_uncertainty or unlocated_local:
            slot.update(status="uncertain", reason="local_inventory_ambiguous")
        else:
            slot.update(status="missing", reason=None)

    return slots


def _mark_incomplete_albums_stale(folder_id: int, release_id: str | None) -> int:
    from ..models import IncompleteAlbum

    with session() as s:
        stmt = select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == folder_id
        )
        if release_id is not None:
            stmt = stmt.where(IncompleteAlbum.mb_album_id == release_id)
        rows = s.exec(stmt).all()
        for row in rows:
            row.stale = True
            s.add(row)
        s.commit()
        return len(rows)


def find_missing_tracks(folder_id: int, ctx=None, *, release_id: str | None = None) -> dict:
    """Compare each indexed local release slot with its MusicBrainz release.

    A missing slot is actionable only when the release response and the local
    slot mapping are both unambiguous. Failed lookups retain the last snapshot
    marked stale; report row IDs remain disposable.
    """
    from ..identify import musicbrainz as mbq
    from ..models import IncompleteAlbum

    with session() as s:
        folder = s.get(LibraryFolder, folder_id)
        stmt = select(Track).where(Track.library_folder_id == folder_id)
        if release_id is not None:
            stmt = stmt.where(Track.mb_album_id == release_id)
        tracks = s.exec(stmt).all()
    if folder is None:
        if ctx:
            ctx.phase("Library folder not found; marking its incomplete-album report stale")
        count = _mark_incomplete_albums_stale(folder_id, release_id)
        return {"missing": [], "count": count, "stale": count}

    # A DB snapshot cannot prove that a missing slot is absent when its library
    # mount is unavailable. Keep the prior report visible but non-actionable.
    if ctx:
        ctx.phase("Checking library availability", item=Path(folder.path).name)
    try:
        with os.scandir(folder.path):
            pass
    except OSError:
        if ctx:
            ctx.phase(
                "Library root is unavailable; preserving the report as stale",
                item=Path(folder.path).name,
            )
        count = _mark_incomplete_albums_stale(folder_id, release_id)
        return {"missing": [], "count": count, "stale": count}

    grouped: dict[str, list[Track]] = {}
    for t in tracks:
        if not t.mb_album_id:
            continue
        grouped.setdefault(t.mb_album_id, []).append(t)

    # A crash or cancellation during the external lookups must not leave an
    # older report looking current.
    _mark_incomplete_albums_stale(folder_id, release_id)

    snapshots: dict[str, dict] = {}
    failed: set[str] = set()
    if ctx:
        if grouped:
            ctx.phase(
                "Refreshing MusicBrainz release inventories",
                item=f"{len(grouped)} album(s)",
            )
        else:
            ctx.phase("No MusicBrainz-linked albums to check")
        ctx.progress(0, len(grouped))
    for i, (mb_album_id, group) in enumerate(grouped.items(), start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(grouped), item=group[0].album or mb_album_id)
        try:
            rel = mbq.fetch_release(mb_album_id)
            if rel.get("id") and rel["id"] != mb_album_id:
                raise ValueError("MusicBrainz returned a different release")
            slots, expected, inventory_complete = _normalize_release_slots(mb_album_id, rel)
            slots = _mark_release_occupancy(
                slots, group, inventory_complete, Path(folder.path)
            )
            remaining = [slot for slot in slots if slot["status"] != "occupied"]
            if remaining or not inventory_complete:
                titles = []
                for slot in remaining:
                    disc, pos = slot["medium_position"], slot["track_position"]
                    label = (
                        f"{disc}-{pos:02d}. " if disc and pos
                        else f"{slot['printed_track_number']}. "
                        if slot["printed_track_number"] else ""
                    )
                    title = slot["title"] or "Unknown track"
                    suffix = " (uncertain)" if slot["status"] == "uncertain" else ""
                    titles.append(f"{label}{title}{suffix}")
                if not inventory_complete and not titles:
                    titles.append("MusicBrainz release inventory is incomplete (uncertain)")
                snapshots[mb_album_id] = {
                    "album": group[0].album or mb_album_id,
                    "artist": group[0].album_artist or group[0].artist or "",
                    "local": len(group),
                    "expected": expected,
                    "missing_titles": titles,
                    "release_tracks": slots,
                    "inventory_complete": inventory_complete,
                }
                if ctx:
                    ctx.log(
                        f"{group[0].album or mb_album_id}: "
                        f"{sum(slot['status'] == 'occupied' for slot in slots)}/{expected} "
                        "release slots occupied"
                    )
        except Exception as e:
            failed.add(mb_album_id)
            log.debug("find_missing_tracks %s: %s", mb_album_id, e)
            if ctx:
                ctx.log(
                    f"{group[0].album or mb_album_id}: MusicBrainz release lookup "
                    f"failed ({type(e).__name__})"
                )

    if ctx:
        ctx.check_cancelled()
        ctx.phase("Saving refreshed incomplete-album results", item=f"{len(snapshots)} album(s)")

    # Update successful release snapshots, retain failed lookups as stale, and
    # remove rows only for successful releases that are now complete or gone.
    with session() as s:
        stmt = select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == folder_id
        )
        if release_id is not None:
            stmt = stmt.where(IncompleteAlbum.mb_album_id == release_id)
        current_rows = s.exec(stmt).all()
        rows_by_release = {row.mb_album_id: row for row in current_rows}
        for release_id, row in rows_by_release.items():
            if release_id in failed:
                row.stale = True
                s.add(row)
            elif release_id not in grouped or release_id not in snapshots:
                s.delete(row)
        for release_id, snapshot in snapshots.items():
            row = rows_by_release.get(release_id)
            if row is None:
                row = IncompleteAlbum(
                    library_folder_id=folder_id,
                    mb_album_id=release_id,
                )
            row.album = snapshot["album"]
            row.artist = snapshot["artist"]
            row.local_count = snapshot["local"]
            row.expected_count = snapshot["expected"]
            row.missing_titles_json = snapshot["missing_titles"]
            row.release_tracks_json = snapshot["release_tracks"]
            row.inventory_complete = snapshot["inventory_complete"]
            row.stale = False
            row.checked_at = now_utc()
            s.add(row)
        s.commit()

    summary = {
        "missing": [
            {k: snapshot[k] for k in ("album", "artist", "local", "expected")}
            for snapshot in list(snapshots.values())[:200]
        ],
        "count": len(snapshots),
        "stale": len(failed),
    }
    if ctx:
        ctx.progress(len(grouped), len(grouped))
    log.info("find_missing_tracks(%d): %s", folder_id, {"count": len(snapshots), "stale": len(failed)})
    if ctx:
        ctx.log(
            f"Checked {len(grouped)} album(s): {len(snapshots)} incomplete/uncertain, "
            f"{len(failed)} stale — see the Library page's Incomplete tab"
        )
    return summary


# ---------------------------------------------------------------------------
# Advisory re-evaluation (moved out of the route layer so chains can reuse it)
# ---------------------------------------------------------------------------


def tag_advisories_for_folder(folder_id: int, ctx=None) -> dict:
    """Re-evaluate the explicit-advisory rating from each track's embedded lyrics."""
    from ..tagging.advisory import is_explicit
    from ..tagging.partial import read_lyrics, write_advisory

    with session() as s:
        tracks = s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
    if ctx:
        ctx.phase(
            "Selecting tracks for advisory re-evaluation",
            item=f"{len(tracks)} indexed track(s)",
        )
    items = [
        (t.id, Path(t.path))
        for t in tracks if not t.protected and Path(t.path).exists()
    ]
    if ctx:
        if items:
            ctx.phase(
                "Re-evaluating advisory ratings from embedded lyrics",
                item=f"{len(items)} eligible track(s)",
            )
        else:
            ctx.phase("No eligible tracks to re-evaluate advisories")
        ctx.progress(0, len(items))

    tagged = 0
    for i, (track_id, p) in enumerate(items, start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(items), item=p.name)
        try:
            # path_lock around the read-then-write pair: the advisory is
            # derived from the lyrics read moments earlier, so nothing may
            # rewrite the file in between.
            with filelock.path_lock(p):
                if _track_mutation_blocked(track_id, p):
                    continue
                lyrics = read_lyrics(p)
                if not lyrics:
                    continue
                advisory = 1 if is_explicit(lyrics) else 0
                write_advisory(p, advisory)
            tagged += 1
            # Reflect the re-evaluated rating (and the fact that lyrics are
            # present) in the DB so the dashboard stays accurate. The advisory
            # is already on disk; a DB failure is a recoverable cache miss, so
            # log it explicitly rather than masking it as a write failure.
            try:
                with session() as s2:
                    t = s2.get(Track, track_id)
                    if t and t.path == str(p):
                        t.advisory = advisory
                        t.has_lyrics = True
                        s2.add(t)
                        s2.commit()
            except Exception as e:
                log.exception(
                    "tag-advisories: DB sync failed for %s (advisory already written)", p
                )
                if ctx:
                    ctx.log(
                        f"Advisory was written but its index update failed for {p}: {e}"
                    )
        except Exception as e:
            log.exception("tag-advisories: failed for %s", p)
            if ctx:
                ctx.log(f"Failed to update advisory for {p}: {e}")
    if ctx:
        ctx.progress(len(items), len(items))
        ctx.log(f"Advisory re-evaluated for {tagged}/{len(items)} track(s) with lyrics")
    return {"processed": len(items), "tagged": tagged}


# ---------------------------------------------------------------------------
# Genre backfill (only fills tracks that currently have no genre)
# ---------------------------------------------------------------------------


def fix_genres_for_folder(folder_id: int, ctx=None) -> dict:
    """Backfill missing genres from MusicBrainz for tracks that have none.

    Only tracks whose embedded genre is empty are touched — an existing genre is
    never overwritten. Genres come from the recording's community tags, falling
    back to the release-group's (which is far more often tagged). Tracks with no
    MusicBrainz id, and those whose MB entries carry no usable tags, are left as
    they are and counted separately in the summary.
    """
    from ..identify import musicbrainz as mbq
    from ..tagging.partial import read_genre, write_genre

    with session() as s:
        tracks = s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
    if ctx:
        ctx.phase(
            "Selecting tracks eligible for genre backfill",
            item=f"{len(tracks)} indexed track(s)",
        )
    items = [
        (t.id, t.mb_track_id, t.mb_release_group_id, Path(t.path))
        for t in tracks
        if not t.protected
        and (t.mb_track_id or t.mb_release_group_id)
        and Path(t.path).exists()
    ]
    if ctx:
        if items:
            ctx.phase("Checking eligible tracks for missing genres", item=f"{len(items)} track(s)")
        else:
            ctx.phase("No eligible MusicBrainz-linked tracks for genre backfill")
        ctx.progress(0, len(items))

    filled = 0
    had_genre = 0
    no_data = 0
    for i, (track_id, mb_track_id, mb_rg_id, p) in enumerate(items, start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(items), item=p.name)
        try:
            with filelock.path_lock(p):
                if _track_mutation_blocked(track_id, p):
                    continue
                if read_genre(p):
                    had_genre += 1
                    continue
            # The network fetch happens outside the file lock (like fetch_covers):
            # the derived genres depend only on MusicBrainz, not on file state, so
            # there is no read-then-write pair to protect until the actual save.
            genres: list[str] = []
            if mb_track_id:
                try:
                    rec = mbq.fetch_recording(mb_track_id)
                    genres = mbq.derive_genres(rec.get("tag-list") or [])
                except Exception as e:
                    log.exception("fix-genres: recording fetch failed for %s", p)
                    if ctx:
                        ctx.log(f"MusicBrainz recording genre lookup failed for {p}: {e}")
            if not genres and mb_rg_id:
                try:
                    rg = mbq.fetch_release_group(mb_rg_id)
                    genres = mbq.derive_genres(rg.get("tag-list") or [])
                except Exception as e:
                    log.exception("fix-genres: release-group fetch failed for %s", p)
                    if ctx:
                        ctx.log(f"MusicBrainz release-group genre lookup failed for {p}: {e}")
            if not genres:
                no_data += 1
                continue
            with filelock.path_lock(p):
                if _track_mutation_blocked(track_id, p):
                    continue
                if read_genre(p):
                    had_genre += 1
                    continue
                write_genre(p, genres)
            filled += 1
        except Exception as e:
            log.exception("fix-genres: failed for %s", p)
            if ctx:
                ctx.log(f"Failed to write genre for {p}: {e}")
    if ctx:
        ctx.progress(len(items), len(items))
        ctx.log(
            f"Genres filled for {filled}/{len(items)} track(s) "
            f"({had_genre} already had a genre, {no_data} had no MusicBrainz genre available)"
        )
    return {"processed": len(items), "tagged": filled}


# ---------------------------------------------------------------------------
# Duplicate finder (report-only)
# ---------------------------------------------------------------------------


def duplicate_groups(tracks: list[Track]) -> list[list[Track]]:
    """Group likely duplicate tracks. Pure — no disk or DB access.

    Two signals, checked in order of confidence:
    1. identical MusicBrainz recording IDs;
    2. identical normalized (artist, title) with durations within 3 seconds
       (live takes and remixes routinely share a title, so tag matches alone
       don't count).

    Shared by the ``find_duplicates`` action (job-log report) and the
    Completions page's live duplicates section.
    """
    by_mbid: dict[str, list[Track]] = {}
    by_tags: dict[tuple[str, str], list[Track]] = {}
    for t in tracks:
        if t.mb_track_id:
            by_mbid.setdefault(t.mb_track_id, []).append(t)
        if t.title and t.artist:
            by_tags.setdefault(
                (normalize_identity(t.artist), normalize_identity(t.title)), []
            ).append(t)

    groups: list[list[Track]] = [g for g in by_mbid.values() if len(g) > 1]
    seen_paths = {t.path for g in groups for t in g}
    for g in by_tags.values():
        cand = [t for t in g if t.path not in seen_paths]
        if len(cand) < 2:
            continue
        cand = [t for t in cand if t.duration is not None]
        if len(cand) < 2:
            continue
        cand.sort(key=lambda t: float(t.duration))
        cluster: list[Track] = [cand[0]]
        for t in cand[1:]:
            if abs(float(t.duration) - float(cluster[-1].duration)) <= DURATION_TOLERANCE_SECONDS:
                cluster.append(t)
            else:
                if len(cluster) > 1:
                    groups.append(cluster)
                cluster = [t]
        if len(cluster) > 1:
            groups.append(cluster)
    return groups


def duplicate_album_groups(tracks: list[Track]) -> list[list[str]]:
    """Album-level duplicates: the same (artist, album) — folded for case,
    punctuation and edition suffixes — living in more than one directory.
    Returns groups of distinct album directory paths. Pure; read-only signal
    for the Completions page (cleanup owns the actual merging)."""
    dirs_by_key: dict[tuple[str, str], set[str]] = {}
    for t in tracks:
        if not t.album:
            continue
        key = (artist_fold_key(t.album_artist or t.artist or ""), album_fold_key(t.album))
        if not key[0] or not key[1]:
            continue
        dirs_by_key.setdefault(key, set()).add(str(Path(t.path).parent))
    return [sorted(dirs) for dirs in dirs_by_key.values() if len(dirs) > 1]


def find_duplicates(folder_id: int, ctx=None) -> dict:
    """Report likely duplicate tracks (see :func:`duplicate_groups`).
    Never deletes anything."""
    with session() as s:
        tracks = s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
    if ctx:
        ctx.phase(
            "Selecting existing files for duplicate checks",
            item=f"{len(tracks)} indexed track(s)",
        )
    tracks = [t for t in tracks if Path(t.path).exists()]

    if ctx:
        if tracks:
            ctx.phase("Grouping files to find likely duplicates", item=f"{len(tracks)} audio file(s)")
        else:
            ctx.phase("No existing audio files to check for duplicates")
        ctx.progress(0, len(tracks))
    groups = duplicate_groups(tracks)

    files = sum(len(g) for g in groups)
    if ctx:
        ctx.progress(len(tracks), len(tracks), item=f"{len(groups)} duplicate group(s)")
        for g in groups[:50]:
            ctx.log(f"duplicate group ({len(g)}): " + " | ".join(t.path for t in g))
        ctx.log(f"Found {len(groups)} duplicate group(s) covering {files} file(s) — report only, nothing deleted")
    log.info("find_duplicates(%d): %d groups", folder_id, len(groups))
    return {"groups": len(groups), "files": files}


# ---------------------------------------------------------------------------
# Junk pruning
# ---------------------------------------------------------------------------

# Conservative on purpose: only files that are unambiguously OS/transfer litter.
_JUNK_NAMES = {"thumbs.db", ".ds_store", "desktop.ini", "albumartsmall.jpg"}
_JUNK_SUFFIXES = {".tmp", ".part", ".crdownload"}


def _find_dead_folders(lib_root: Path, qroot: Path | None = None, ctx=None) -> list[Path]:
    """Return directories under ``lib_root`` that hold leftover files but no
    audio anywhere below them (a ``cover.jpg`` / orphan ``.lrc`` left by a manual
    move). Logs each when ``ctx`` is given; skips the quarantine root. Shared by
    ``prune_library`` (report) and ``cleanup_library`` (quarantine)."""
    from ..ingest.pipeline import SUPPORTED_EXTS

    dead: list[Path] = []
    audio_orphan_discs = _audio_bearing_orphan_discs(lib_root, qroot)
    for dirpath, dirnames, filenames in os.walk(lib_root):
        d = Path(dirpath)
        if d == lib_root:
            continue
        if qroot is not None and _is_under(d, qroot):
            dirnames[:] = []
            continue
        if any(_is_under(d, disc) for disc in audio_orphan_discs):
            dirnames[:] = []
            continue
        if qroot is not None:
            _skip_trash(d, dirnames, qroot)
        subtree_files: list[str] = []
        subtree_has_audio = False
        for _dp, _dn, fns in os.walk(d):
            nested = Path(_dp)
            if qroot is not None and _is_under(nested, qroot):
                _dn[:] = []
                continue
            if qroot is not None:
                _skip_trash(nested, _dn, qroot)
            for fn in fns:
                subtree_files.append(fn)
                if Path(fn).suffix.lower() in SUPPORTED_EXTS:
                    subtree_has_audio = True
        if subtree_files and not subtree_has_audio:
            if ctx:
                sample = ", ".join(sorted(set(subtree_files))[:5])
                ctx.log(f"dead folder (no audio below, leftover files: {sample}): {d}")
            dead.append(d)
            dirnames[:] = []  # don't also descend into this dead subtree
    return dead


# "Disc N"/"CD 1"-style subfolder names, used by the orphan-disc report below.
_DISC_RE = re.compile(r"^(?:disc|cd|disk)\s*0*(\d+)$", re.IGNORECASE)


def _report_dead_folders(lib_root: Path, ctx=None) -> int:
    """Report (never delete) two classes of suspicious directory:

    * folders with no audio anywhere below them but leftover files (via
      :func:`_find_dead_folders`);
    * album folders that contain only ``Disc NN`` subfolders with disc 1
      absent — the orphan-disc symptom (the real fix is finding the missing
      discs via ``find_missing_tracks``).

    Report-only: deleting these is a judgement call the maintainer should make.
    """
    qroot = _quarantine_root(lib_root)
    reported = len(_find_dead_folders(lib_root, qroot=qroot, ctx=ctx))
    for d, disc_subs in _find_orphan_disc_albums(lib_root, qroot):
        nums = {int(m.group(1)) for m in (_DISC_RE.match(c) for c in disc_subs) if m}
        if ctx:
            ctx.log(f"orphan disc(s) — disc 1 missing under {d}: discs {sorted(nums)}")
        reported += 1
    return reported


def _find_orphan_disc_albums(
    lib_root: Path, qroot: Path | None = None
) -> list[tuple[Path, list[str]]]:
    """Find albums with numbered disc folders but no disc 1 or loose audio."""
    from ..ingest.pipeline import SUPPORTED_EXTS

    orphan_albums = []
    for dirpath, dirnames, filenames in os.walk(lib_root):
        d = Path(dirpath)
        if d == lib_root:
            continue
        if qroot is not None and _is_under(d, qroot):
            dirnames[:] = []
            continue
        if qroot is not None:
            _skip_trash(d, dirnames, qroot)
        disc_subs = [c for c in dirnames if _DISC_RE.match(c)]
        direct_audio = any(Path(fn).suffix.lower() in SUPPORTED_EXTS for fn in filenames)
        if disc_subs and not direct_audio:
            nums = {int(m.group(1)) for m in (_DISC_RE.match(c) for c in disc_subs) if m}
            if nums and 1 not in nums:
                orphan_albums.append((d, disc_subs))
    return orphan_albums


def _audio_bearing_orphan_discs(
    lib_root: Path, qroot: Path | None = None,
) -> set[Path]:
    return {
        album / disc
        for album, discs in _find_orphan_disc_albums(lib_root, qroot)
        for disc in discs
        if _count_audio(album / disc)
    }


def prune_library(folder_id: int, ctx=None) -> dict:
    """Delete known junk, quarantine non-audio dead-folder leftovers, and prune
    empty directories. Audio and other files in audio-bearing orphan discs stay
    in place."""
    from .organizer import _prune_empty_dirs

    with session() as s:
        folder = s.get(LibraryFolder, folder_id)
        lib_root = Path(folder.path) if folder else None
    if lib_root is None:
        if ctx:
            ctx.phase("Library folder not found; pruning has no work to do")
        return {"junk_removed": 0, "quarantined": 0, "dirs_removed": 0, "dead_reported": 0}

    junk: list[Path] = []
    all_dirs: set[Path] = set()
    qroot = _quarantine_root(lib_root)
    if ctx:
        ctx.phase("Scanning the library for recognized junk", item=lib_root.name)
    for dirpath, _dirnames, filenames in os.walk(lib_root):
        d = Path(dirpath)
        if _is_under(d, qroot):
            _dirnames[:] = []
            continue
        _skip_trash(d, _dirnames, qroot)
        all_dirs.add(d)
        for fn in filenames:
            if fn.lower() in _JUNK_NAMES or Path(fn).suffix.lower() in _JUNK_SUFFIXES:
                junk.append(d / fn)

    if ctx:
        if junk:
            ctx.phase("Removing recognized junk files", item=f"{len(junk)} file(s)")
        else:
            ctx.phase("No recognized junk found; checking for dead folders", item=lib_root.name)
        ctx.progress(0, len(junk))
    removed = 0
    run_ts = now_utc().strftime("%Y%m%dT%H%M%SZ")
    for i, f in enumerate(junk, start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(junk), item=f.name)
        try:
            f.unlink()
            removed += 1
            if ctx:
                ctx.log(f"deleted {f}")
        except OSError as e:
            if ctx:
                ctx.log(f"could not delete {f}: {e}")

    quarantined = 0
    if ctx:
        ctx.phase("Searching for dead folders and orphaned leftovers", item=lib_root.name)
    dead_folders = _find_dead_folders(lib_root, qroot=qroot, ctx=ctx)
    if ctx:
        if dead_folders:
            ctx.phase(
                "Quarantining dead-folder leftovers",
                item=f"{len(dead_folders)} folder(s)",
            )
        else:
            ctx.phase("No dead-folder leftovers to quarantine")
    for dead_dir in dead_folders:
        for dirpath, dirnames, filenames in os.walk(dead_dir):
            current_dir = Path(dirpath)
            if _is_under(current_dir, qroot):
                dirnames[:] = []
                continue
            _skip_trash(current_dir, dirnames, qroot)
            all_dirs.add(current_dir)
            for filename in filenames:
                leftover = current_dir / filename
                if _quarantine_file(leftover, lib_root, qroot, run_ts, ctx):
                    quarantined += 1
                    if ctx:
                        ctx.log(f"quarantined dead-folder leftover {leftover}")

    if quarantined:
        _exclude_quarantine_from_scans(qroot)
    if ctx:
        ctx.phase("Removing empty library directories", item=f"{len(all_dirs)} scanned folder(s)")
    dirs_removed = _prune_empty_dirs(all_dirs, lib_root)
    if ctx:
        ctx.phase("Checking for remaining dead folders", item=lib_root.name)
    dead_reported = _report_dead_folders(lib_root, ctx)
    if ctx:
        ctx.progress(len(junk), len(junk))
        ctx.log(
            f"Removed {removed} junk file(s), quarantined {quarantined} dead-folder "
            f"leftover(s), and pruned {dirs_removed} empty dir(s); "
            f"{dead_reported} dead/orphan-disc folder(s) reported (not deleted)"
        )
    log.info(
        "prune_library(%d): %d junk, %d quarantined, %d dirs, %d dead reported",
        folder_id, removed, quarantined, dirs_removed, dead_reported,
    )
    return {
        "junk_removed": removed, "quarantined": quarantined,
        "dirs_removed": dirs_removed, "dead_reported": dead_reported,
    }


# ---------------------------------------------------------------------------
# Cleanup: merge edition-suffix twin folders, dedupe covers, quarantine dead
# folders/leftovers. Report-only by default; the apply variant moves files but
# NEVER deletes anything — leftovers go to a quarantine (trash) directory.
# ---------------------------------------------------------------------------

_QUARANTINE_DIRNAME = ".dragontag-trash"

# Image files that plausibly hold album cover art (case-insensitive), including
# duplicate spellings ("cover (1).jpg", "Folder.png", "front.jpeg").
_COVER_RE = re.compile(
    r"^(cover|folder|front|album ?art)(\s*\(\d+\))?\.(jpe?g|png)$", re.IGNORECASE
)


def _is_under(p: Path, root: Path) -> bool:
    """True if ``p`` is ``root`` or lives beneath it."""
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def _quarantine_root(lib_root: Path) -> Path:
    from ..config import settings

    q = (settings().quarantine_path or "").strip()
    return Path(q) if q else lib_root / _QUARANTINE_DIRNAME


def _skip_trash(parent: Path, dirnames: list[str], qroot: Path) -> None:
    """Keep cleanup walks out of quarantine and acquisition storage."""
    dirnames[:] = [
        dn for dn in dirnames
        if not dn.startswith(_QUARANTINE_DIRNAME) and not _is_under(parent / dn, qroot)
        and not is_acquisition_input(parent / dn)
    ]


def _skip_protected_subtrees(
    parent: Path, dirnames: list[str], protected_dirs: set[Path],
) -> bool:
    """Skip a protected directory and everything below it during a tree walk."""
    if any(_is_under(parent, protected) for protected in protected_dirs):
        dirnames[:] = []
        return True
    dirnames[:] = [
        name for name in dirnames
        if not any(_is_under(parent / name, protected) for protected in protected_dirs)
    ]
    return False


def _exclude_quarantine_from_scans(qroot: Path) -> None:
    from ..config import settings, store

    qstr = str(qroot)
    if qstr not in settings().scan_exclude_dirs:
        def _add(current):
            dirs = list(current.scan_exclude_dirs)
            if qstr not in dirs:
                dirs.append(qstr)
            return {"scan_exclude_dirs": dirs}
        store().transact(_add)


def _count_audio(d: Path) -> int:
    from ..ingest.pipeline import SUPPORTED_EXTS

    n = 0
    for _dp, _dn, fns in os.walk(d):
        n += sum(1 for f in fns if Path(f).suffix.lower() in SUPPORTED_EXTS)
    return n


def _quarantine_file(
    f: Path, lib_root: Path, qroot: Path, run_ts: str, ctx=None
) -> bool:
    """Move non-audio ``f`` into ``qroot/<run_ts>/<rel-to-lib_root>`` (unique on
    collision). Audio is never quarantined. Returns True when moved."""
    from ..ingest.pipeline import SUPPORTED_EXTS

    if f.suffix.lower() in SUPPORTED_EXTS:
        return False  # invariant: audio is never trashed
    try:
        dest = qroot / run_ts / f.relative_to(lib_root)
    except ValueError:
        dest = qroot / run_ts / f.name
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest = unique_path(dest)
        with filelock.path_lock(f):
            res = _safe_move(f, dest, overwrite=False)
    except OSError as e:
        log.exception("cleanup: quarantine failed for %s", f)
        if ctx:
            ctx.log(f"cleanup: could not quarantine {f}: {e}")
        return False
    if not res.moved:
        if ctx:
            ctx.log(f"cleanup: could not quarantine {f} (conflict)")
        return False
    return True


def _file_digest(p: Path) -> str | None:
    """SHA-256 of a file's bytes, or None when unreadable. Used to tell a
    byte-identical duplicate cover (safe to quarantine) from a genuinely
    different image (must never leave the album folder)."""
    import hashlib

    try:
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _find_cover(d: Path) -> Path | None:
    """The canonical ``cover.jpg`` in ``d`` (case-insensitive), if present."""
    try:
        for entry in os.scandir(d):
            if entry.is_file() and entry.name.lower() == "cover.jpg":
                return Path(entry.path)
    except OSError:
        pass
    return None


def _cover_images(d: Path) -> list[Path]:
    """Cover-art candidate images directly in ``d`` (not recursive)."""
    out: list[Path] = []
    try:
        for entry in os.scandir(d):
            if entry.is_file() and _COVER_RE.match(entry.name):
                out.append(Path(entry.path))
    except OSError:
        pass
    return out


def _dedupe_covers_in_dir(
    d: Path, lib_root: Path, qroot: Path, run_ts: str, apply: bool, ctx=None
) -> int:
    """Keep one canonical ``cover.jpg`` in ``d`` (prefer an existing one, else
    promote the widest candidate). **Only byte-identical duplicates of the
    canonical cover are quarantined** — a visually distinct image is never
    moved out of its album folder (an earlier, more aggressive version of this
    pass is how a real library lost its covers to the trash). Returns the
    number of identical duplicates removed. No-op when 0/1 candidates exist."""
    imgs = _cover_images(d)
    if len(imgs) < 2:
        return 0
    canonical = _find_cover(d)
    promoted_src: Path | None = None
    if canonical is None:
        # Promote the widest candidate to cover.jpg. Track its original path so
        # the dedupe loop skips it by identity (it may have just moved).
        promoted_src = max(imgs, key=lambda p: (_image_width(p) or 0, p.name))
        canonical = promoted_src
        target = d / "cover.jpg"
        if apply and promoted_src != target:
            try:
                with filelock.path_lock(promoted_src):
                    res = _safe_move(promoted_src, target, overwrite=False)
                if res.moved:
                    canonical = target
            except OSError as e:
                log.exception("cleanup: cover promote failed for %s", promoted_src)
                if ctx:
                    ctx.log(f"cleanup: could not promote cover {promoted_src}: {e}")
        elif not apply:
            ctx and ctx.log(f"would promote {promoted_src.name} -> cover.jpg in {d}")
    removed = 0
    canonical_digest = _file_digest(canonical)
    for img in imgs:
        if img == promoted_src or img.resolve() == canonical.resolve():
            continue
        if canonical_digest is not None and _file_digest(img) == canonical_digest:
            if apply:
                if _quarantine_file(img, lib_root, qroot, run_ts, ctx):
                    removed += 1
            else:
                ctx and ctx.log(f"would quarantine byte-identical duplicate cover {img}")
                removed += 1
        else:
            ctx and ctx.log(f"cleanup: keeping distinct image {img} (not a duplicate)")
    return removed


def _merge_twin_folder(
    s, loser: Path, target: Path, lib_root: Path, qroot: Path, run_ts: str,
    pathmap: dict, apply: bool, source_dirs: set[Path], ctx=None,
    *, album_level: bool = True, protected_dirs: set[Path] | None = None,
) -> dict:
    """Move every file out of ``loser`` into ``target``: audio preserves its
    relative sub-path, cover art is handled conservatively (see below), and
    everything else is quarantined. Track rows are repointed and committed per
    move. Returns per-loser counters.

    Cover handling depends on the merge level. ``album_level=True`` (album
    twins): the loser's images are elected against the target's ``cover.jpg``
    (widest wins, distinct losers stay in the album folder under unique
    names, only byte-identical duplicates are quarantined).
    ``album_level=False`` (artist twins): loser and target are whole artist
    trees, so each image simply follows its relative sub-path into the target
    — the same identical-duplicate/unique-name rules apply on collision."""
    from ..ingest.pipeline import SUPPORTED_EXTS

    counts = {"audio_moved": 0, "quarantined": 0, "skipped_protected": 0,
              "conflicts": 0, "covers_deduped": 0}
    loser_images: list[Path] = []
    for dp, dirnames, fns in os.walk(loser):
        d = Path(dp)
        if protected_dirs and _skip_protected_subtrees(d, dirnames, protected_dirs):
            continue
        # The audio move below owns its matching lyric sidecar.  Remember the
        # pairs from the walk snapshot so filesystem-dependent filename order
        # cannot quarantine the .lrc before its audio file is processed.
        audio_stems = {
            Path(fn).stem for fn in fns if Path(fn).suffix.lower() in SUPPORTED_EXTS
        }
        for fn in fns:
            if ctx:
                ctx.check_cancelled()
            src = Path(dp) / fn
            ext = src.suffix.lower()
            if ext in SUPPORTED_EXTS:
                t = pathmap.get(str(src))
                if t is not None and t.protected:
                    counts["skipped_protected"] += 1
                    ctx and ctx.log(f"cleanup: skip protected {src}")
                    continue
                dest = target / src.relative_to(loser)
                if not apply:
                    ctx and ctx.log(f"would move {src} -> {dest}")
                    counts["audio_moved"] += 1
                    continue
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with filelock.path_lock(src):
                        blocked = _track_mutation_blocked(t.id, src) if t is not None else None
                        if blocked in {"protected", "track_changed"}:
                            if blocked == "protected":
                                counts["skipped_protected"] += 1
                            ctx and ctx.log(f"cleanup: skip {blocked.replace('_', ' ')} track {src}")
                            continue
                        res = _safe_move(src, dest, overwrite=False)
                        if res.conflict:
                            counts["conflicts"] += 1
                            dest = unique_path(dest)
                            res = _safe_move(src, dest, overwrite=False)
                        if res.moved:
                            _move_lyric_sidecar(src, dest)
                except OSError as e:
                    log.exception("cleanup: audio move failed for %s", src)
                    if ctx:
                        ctx.log(f"cleanup: could not move audio {src}: {e}")
                    continue
                if not res.moved:
                    ctx and ctx.log(f"cleanup: could not move {src} -> {dest}")
                    continue
                _update_track_path(s, str(src), str(dest))
                source_dirs.add(src.parent)
                s.commit()
                counts["audio_moved"] += 1
            elif ext == ".lrc" and src.stem in audio_stems:
                continue
            elif _COVER_RE.match(fn) and album_level:
                loser_images.append(src)  # elected after the walk
            elif _COVER_RE.match(fn):
                # Artist-level merge: the image belongs to an album subfolder —
                # follow the relative sub-path into the target artist tree.
                dest = target / src.relative_to(loser)
                if not apply:
                    ctx and ctx.log(f"would relocate cover {src} -> {dest}")
                    if dest.exists() and _file_digest(src) == _file_digest(dest):
                        counts["covers_deduped"] += 1
                    continue
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.exists():
                        if _file_digest(src) == _file_digest(dest):
                            if _quarantine_file(src, lib_root, qroot, run_ts, ctx):
                                counts["covers_deduped"] += 1
                            continue
                        dest = unique_path(dest)
                    with filelock.path_lock(src):
                        res = _safe_move(src, dest, overwrite=False)
                    if not res.moved:
                        ctx and ctx.log(f"cleanup: could not relocate cover {src}")
                except OSError as e:
                    log.exception("cleanup: cover relocate failed for %s", src)
                    if ctx:
                        ctx.log(f"cleanup: could not relocate cover {src}: {e}")
            else:
                if apply:
                    if _quarantine_file(src, lib_root, qroot, run_ts, ctx):
                        counts["quarantined"] += 1
                else:
                    ctx and ctx.log(f"would quarantine {src}")
                    counts["quarantined"] += 1

    # Cover election: keep the widest cover.jpg between the loser and the
    # target. **Nothing visually distinct ever goes to the trash**: only a
    # byte-identical duplicate of the elected cover is quarantined; every
    # other loser image is moved INTO the target album folder under a unique
    # name so the user never loses art (the old quarantine-the-loser behavior
    # emptied a real library's covers into .dragontag-trash).
    if loser_images:
        best = max(loser_images, key=lambda p: (_image_width(p) or 0, p.name))
        target_cover = _find_cover(target)
        promote = target_cover is None or (
            (_image_width(best) or 0) > (_image_width(target_cover) or 0)
        )
        if not apply:
            ctx and ctx.log(
                f"would elect cover for {target.name} "
                f"({'loser' if promote else 'target'} wins); distinct loser "
                f"images move into {target.name}, identical duplicates to trash"
            )
            # report count comes from the per-image loop below (avoid double count)
        elif promote:
            if target_cover is not None:
                # The displaced target cover stays in its folder under a
                # unique name unless it's byte-identical to the winner.
                if _file_digest(target_cover) == _file_digest(best):
                    if _quarantine_file(target_cover, lib_root, qroot, run_ts, ctx):
                        counts["covers_deduped"] += 1
                else:
                    try:
                        with filelock.path_lock(target_cover):
                            _safe_move(
                                target_cover,
                                unique_path(target / f"cover.old{target_cover.suffix}"),
                                overwrite=False,
                            )
                    except OSError as e:
                        log.exception("cleanup: cover shuffle failed for %s", target_cover)
                        if ctx:
                            ctx.log(f"cleanup: could not move displaced cover {target_cover}: {e}")
            try:
                with filelock.path_lock(best):
                    _safe_move(best, target / "cover.jpg", overwrite=False)
            except OSError as e:
                log.exception("cleanup: cover promote failed for %s", best)
                if ctx:
                    ctx.log(f"cleanup: could not promote cover {best}: {e}")
        # Remaining loser images: identical duplicates of the elected cover
        # are quarantined; distinct images move into the target folder.
        elected = _find_cover(target)
        elected_digest = _file_digest(elected) if elected else None
        for img in loser_images:
            if promote and img == best:
                continue
            if not apply:
                ctx and ctx.log(f"would keep/relocate cover {img} into {target.name}")
                continue
            if elected_digest is not None and _file_digest(img) == elected_digest:
                if _quarantine_file(img, lib_root, qroot, run_ts, ctx):
                    counts["covers_deduped"] += 1
                continue
            try:
                with filelock.path_lock(img):
                    res = _safe_move(img, unique_path(target / img.name), overwrite=False)
                if not res.moved:
                    ctx and ctx.log(f"cleanup: could not relocate cover {img}")
            except OSError as e:
                log.exception("cleanup: cover relocate failed for %s", img)
                if ctx:
                    ctx.log(f"cleanup: could not relocate cover {img}: {e}")
    return counts


def _merge_artist_twins(
    s, lib_root: Path, qroot: Path, run_ts: str, pathmap: dict,
    apply: bool, source_dirs: set[Path], result: dict,
    protected_dirs: set[Path], ctx=None,
) -> None:
    """Pass 0: merge top-level artist directories that fold equal
    (``fakemink`` / ``Fakemink`` — case, curly-quote and dash variants only).

    This is the repair for the case-twin trees that produced phantom files on
    case-insensitive views of the library share. Grouping is **strict
    ``fold_text`` equality — never edition folding, never fuzzy matching**: a
    false artist merge would be catastrophic, so ``jonatan leandoer96`` and
    ``Jonatan Leandoer127`` (different digits) correctly stay separate.

    Target election: most audio, then the artist spelling the indexed tracks'
    ``album_artist`` tags use most, then lexicographic for determinism. Losers
    are merged with the same machinery as album twins
    (:func:`_merge_twin_folder` — preserves relative sub-paths so whole album
    directories nest correctly, repoints Track rows, skips protected tracks).
    """
    groups: dict[str, list[Path]] = {}
    for d in sorted(p for p in lib_root.iterdir() if p.is_dir()):
        if is_acquisition_input(d) or _is_under(d, qroot) or d.name.startswith(_QUARANTINE_DIRNAME):
            continue
        key = fold_text(d.name)
        if key:
            groups.setdefault(key, []).append(d)

    for _key, group in groups.items():
        if len(group) < 2:
            continue
        if ctx:
            ctx.check_cancelled()
        result["artist_twin_groups"] += 1

        # Majority album_artist spelling among tracks indexed under the group.
        spellings: Counter[str] = Counter()
        for t in pathmap.values():
            if not t.album_artist:
                continue
            p = Path(t.path)
            if any(_is_under(p, d) for d in group):
                spellings[t.album_artist] += 1

        target = sorted(
            group,
            key=lambda d: (-_count_audio(d), -spellings.get(d.name, 0), d.name),
        )[0]
        losers = [d for d in group if d != target]
        if ctx:
            ctx.log(
                f"artist twin group -> keep {target.name!r}: "
                f"{[d.name for d in losers]}"
                + ("" if apply else " (report only)")
            )
        for loser in losers:
            c = _merge_twin_folder(
                s, loser, target, lib_root, qroot, run_ts, pathmap,
                apply, source_dirs, ctx, album_level=False,
                protected_dirs=protected_dirs,
            )
            for k in ("audio_moved", "quarantined", "skipped_protected",
                      "conflicts", "covers_deduped"):
                result[k] += c[k]
            if apply:
                source_dirs.add(loser)


def cleanup_library(folder_id: int, ctx=None, *, apply: bool = False) -> dict:
    """Merge case-twin artist folders and edition-suffix twin album folders,
    dedupe byte-identical cover art and quarantine dead folders/leftovers.
    **Report-only by default**; ``apply=True`` moves files and quarantines
    leftovers into ``<library>/.dragontag-trash`` (or the configured
    ``quarantine_path``) but never deletes anything and never quarantines a
    visually distinct cover image.

    Artist twins (``fakemink`` / ``Fakemink``) are merged first, then album
    twins (``Afraid`` / ``Afraid - Single`` / ``Afraid (Deluxe)``) into one
    elected target, preserving each file's ``Disc N`` sub-path; tag values are
    left untouched (a Retag pass owns tag agreement). Protected tracks are
    never moved.
    """
    mode = "apply" if apply else "report"
    with session() as s:
        folder = s.get(LibraryFolder, folder_id)
        if folder:
            lib_root = Path(folder.path)
            pathmap = {
                t.path: t
                for t in s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
            }
    if not folder:
        if ctx:
            ctx.phase("Library folder not found; cleanup has no work to do")
        return {"mode": mode, "twin_groups": 0}

    qroot = _quarantine_root(lib_root)
    run_ts = now_utc().strftime("%Y%m%dT%H%M%SZ")
    result = {
        "mode": mode, "twin_groups": 0, "artist_twin_groups": 0,
        "audio_moved": 0, "quarantined": 0,
        "covers_deduped": 0, "dead_folders": 0, "dirs_removed": 0,
        "skipped_protected": 0, "conflicts": 0,
    }
    source_dirs: set[Path] = set()
    quarantined_anything = False

    if not lib_root.exists():
        if ctx:
            ctx.phase("Library root does not exist; cleanup has no work to do", item=lib_root.name)
            ctx.log(f"library root does not exist: {lib_root}")
        return result

    if ctx:
        ctx.phase("Scanning for audio-bearing orphan discs", item=lib_root.name)
    audio_orphan_discs = _audio_bearing_orphan_discs(lib_root, qroot)

    # 0. Artist-level case-twin merge (fakemink/Fakemink) — before the album
    #    pass so album twins are then deduped inside the single merged artist.
    if ctx:
        ctx.phase(
            "Checking artist folders for case twins",
            item=f"{lib_root.name} ({mode})",
        )
    with session() as s:
        _merge_artist_twins(
            s, lib_root, qroot, run_ts, pathmap, apply, source_dirs, result,
            audio_orphan_discs, ctx,
        )
        if apply and result["quarantined"]:
            quarantined_anything = True

    # 1. Twin-folder merge, grouped per artist directory.
    if ctx:
        ctx.phase("Checking album folders for edition twins", item=lib_root.name)
    with session() as s:
        for artist_dir in sorted(p for p in lib_root.iterdir() if p.is_dir()):
            if (
                is_acquisition_input(artist_dir)
                or _is_under(artist_dir, qroot)
                or artist_dir.name.startswith(_QUARANTINE_DIRNAME)
            ):
                continue
            if ctx:
                ctx.check_cancelled()
            albums = [p for p in artist_dir.iterdir() if p.is_dir() and not is_acquisition_input(p)]
            groups: dict[str, list[Path]] = {}
            for a in albums:
                key = album_fold_key(a.name)
                if key:
                    groups.setdefault(key, []).append(a)
            for key, group in groups.items():
                if len(group) < 2:
                    continue
                result["twin_groups"] += 1
                target = sorted(
                    group,
                    key=lambda d: (-_count_audio(d), strip_edition_suffixes(d.name) != d.name, d.name),
                )[0]
                if ctx:
                    ctx.log(f"twin album group -> keep {target.name}: "
                            f"{[d.name for d in group if d != target]}")
                for loser in group:
                    if loser == target:
                        continue
                    c = _merge_twin_folder(
                        s, loser, target, lib_root, qroot, run_ts, pathmap,
                        apply, source_dirs, ctx,
                        protected_dirs=audio_orphan_discs,
                    )
                    for k in ("audio_moved", "quarantined", "skipped_protected",
                              "conflicts", "covers_deduped"):
                        result[k] += c[k]
                    if apply and c["quarantined"]:
                        quarantined_anything = True

    # 2. Cover dedupe across every album directory (post-merge).
    if ctx:
        ctx.phase("Checking album folders for duplicate cover art", item=lib_root.name)
    for dp, dirnames, _fns in os.walk(lib_root):
        d = Path(dp)
        _skip_trash(d, dirnames, qroot)
        if _skip_protected_subtrees(d, dirnames, audio_orphan_discs):
            continue
        if d == lib_root:
            continue
        n = _dedupe_covers_in_dir(d, lib_root, qroot, run_ts, apply, ctx)
        result["covers_deduped"] += n
        if apply and n:
            quarantined_anything = True

    # 3. Dead folders (no audio anywhere below): quarantine their leftovers.
    if ctx:
        ctx.phase("Searching for dead folders", item=lib_root.name)
    dead = _find_dead_folders(lib_root, qroot, ctx)
    result["dead_folders"] = len(dead)
    if ctx:
        if dead:
            ctx.phase("Reviewing dead-folder leftovers", item=f"{len(dead)} folder(s) ({mode})")
        else:
            ctx.phase("No dead folders found")
    for dd in dead:
        for dp, dirnames, fns in os.walk(dd):
            d = Path(dp)
            if _is_under(d, qroot):
                dirnames[:] = []
                continue
            _skip_trash(d, dirnames, qroot)
            if apply:
                source_dirs.add(d)
            for fn in fns:
                src = d / fn
                if apply:
                    if _quarantine_file(src, lib_root, qroot, run_ts, ctx):
                        result["quarantined"] += 1
                        quarantined_anything = True
                else:
                    ctx and ctx.log(f"would quarantine (dead folder) {src}")
                    result["quarantined"] += 1
        source_dirs.add(dd)

    # Empty orphan-disc trees have no files for _find_dead_folders to report.
    # Include their descendants as candidates; only empty directories are pruned.
    if apply:
        if ctx:
            ctx.phase("Collecting empty orphan-disc directories", item=lib_root.name)
        for album_dir, _disc_subs in _find_orphan_disc_albums(lib_root, qroot):
            source_dirs.update(Path(dp) for dp, _dn, _fns in os.walk(album_dir))

    # 4. Prune emptied directories (apply only).
    if apply and source_dirs:
        from .organizer import _prune_empty_dirs
        if ctx:
            ctx.phase(
                "Pruning emptied source directories",
                item=f"{len(source_dirs)} directory candidate(s)",
            )
        result["dirs_removed"] = _prune_empty_dirs(source_dirs, lib_root)

    # 5. Keep the quarantine root out of future scans/ingests.
    if quarantined_anything:
        if ctx:
            ctx.phase("Excluding the quarantine folder from future scans")
        _exclude_quarantine_from_scans(qroot)

    if ctx:
        summary = (
            f"Cleanup [{mode}]: {result['artist_twin_groups']} artist twin group(s), "
            f"{result['twin_groups']} album twin group(s), "
            f"{result['audio_moved']} audio moved, {result['covers_deduped']} cover(s) deduped, "
            f"{result['dead_folders']} dead folder(s), {result['quarantined']} file(s) quarantined, "
            f"{result['dirs_removed']} dir(s) pruned, {result['skipped_protected']} protected skipped"
        )
        if quarantined_anything:
            summary += f" — quarantine dir: {qroot}"
        ctx.log(summary)
        if not any(result[key] for key in (
            "twin_groups", "artist_twin_groups", "audio_moved",
            "quarantined", "covers_deduped", "dead_folders",
            "dirs_removed", "skipped_protected", "conflicts",
        )):
            ctx.phase("Cleanup found no twin, cover, or dead-folder candidates", item=lib_root.name)
    log.info("cleanup_library(%d)[%s]: %s", folder_id, mode, result)
    return result


# ---------------------------------------------------------------------------
# Health scan (covers/genres snapshot for the Completions page, report-only)
# ---------------------------------------------------------------------------


def scan_health(folder_id: int, ctx=None) -> dict:
    """Snapshot file-bound health gaps for the Completions page: tracks with
    no genre in the file and albums/tracks with no cover art (neither embedded
    art nor a ``cover.jpg`` beside the file). Read-only on audio files; results
    are written delete-then-insert into ``HealthItem`` per category (same
    idiom as ``find_missing_tracks``/``IncompleteAlbum``) so stale findings
    disappear on every run."""
    from ..models import HealthItem
    from ..tagging.partial import read_genre

    with session() as s:
        folder = s.get(LibraryFolder, folder_id)
        tracks = (
            s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
            if folder else []
        )
    if not folder:
        if ctx:
            ctx.phase("Library folder not found; health scan has no work to do")
        return {"ok": False, "reason": "Folder not found"}

    cover_jpg_cache: dict[Path, bool] = {}  # album dir -> has a cover.jpg

    def _dir_has_cover(d: Path) -> bool:
        if d not in cover_jpg_cache:
            cover_jpg_cache[d] = _find_cover(d) is not None
        return cover_jpg_cache[d]

    missing_genre: list[Track] = []
    missing_cover: list[tuple[Track, str]] = []  # (track, signal)
    checked = 0
    if ctx:
        if tracks:
            ctx.phase(
                "Scanning indexed tracks for missing genres and cover art",
                item=f"{len(tracks)} track(s)",
            )
        else:
            ctx.phase("No indexed tracks to scan for health gaps")
        ctx.progress(0, len(tracks))
    for i, t in enumerate(tracks, start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i - 1, len(tracks), item=Path(t.path).name)
        p = Path(t.path)
        if not p.exists():
            continue  # stale row; the scanner owns pruning
        checked += 1
        try:
            if not read_genre(p):
                missing_genre.append(t)
        except Exception as e:
            log.debug("scan_health: unreadable genre for %s", p)
            if ctx:
                ctx.log(f"Could not read genre from {p}: {e}")
        has_sidecar = _dir_has_cover(p.parent)
        if not has_sidecar:
            try:
                data, _ext = _read_embedded_picture(p)
            except Exception as e:
                data = None
                if ctx:
                    ctx.log(f"Could not read embedded cover art from {p}: {e}")
            if not data:
                missing_cover.append((t, "no embedded art, no cover.jpg"))

    if ctx:
        ctx.phase(
            "Saving refreshed health findings",
            item=f"{len(missing_genre)} genre, {len(missing_cover)} cover",
        )
    # Delete-then-insert per (folder, category): stale rows for now-fixed
    # files must disappear.
    with session() as s:
        for cat in ("missing_genre", "missing_cover"):
            for row in s.exec(
                select(HealthItem).where(
                    HealthItem.library_folder_id == folder_id,
                    HealthItem.category == cat,
                )
            ).all():
                s.delete(row)
        for t in missing_genre:
            s.add(HealthItem(
                category="missing_genre", library_folder_id=folder_id,
                track_id=t.id, path=t.path,
                detail_json={"artist": t.artist, "title": t.title, "album": t.album},
            ))
        for t, signal in missing_cover:
            s.add(HealthItem(
                category="missing_cover", library_folder_id=folder_id,
                track_id=t.id, path=t.path,
                detail_json={"artist": t.artist, "title": t.title,
                             "album": t.album, "signal": signal},
            ))
        s.commit()

    if ctx:
        ctx.progress(len(tracks), len(tracks))
    summary = {
        "checked": checked,
        "missing_genre": len(missing_genre),
        "missing_cover": len(missing_cover),
    }
    if ctx:
        ctx.log(
            f"Health scan: {checked} file(s) checked — {len(missing_genre)} without a genre, "
            f"{len(missing_cover)} without any cover art. See the Completions page."
        )
    log.info("scan_health(%d): %s", folder_id, summary)
    return summary


# ---------------------------------------------------------------------------
# Tag validation (report-only)
# ---------------------------------------------------------------------------

_MOJIBAKE_RE = re.compile(r"Ã[\x80-\xbf]|â€|Ð[\x80-\xbf]|ï¿½")


def tag_problems(tracks: list[Track]) -> list[tuple[Track, str]]:
    """Detect tag-health problems. Pure — no disk or DB access. Returns
    (track, message) pairs; the message excludes the filename prefix so
    callers can render it however they like. Shared by the ``validate_tags``
    action and the Completions page's live tag-problems section."""
    problems: list[tuple[Track, str]] = []
    seen_bad_albums: set[str] = set()  # report each suspicious album name once
    for t in tracks:
        if not t.title:
            problems.append((t, "missing title"))
        if not t.artist:
            problems.append((t, "missing artist"))
        if not t.album_artist:
            problems.append((t, "missing album artist"))
        for field in ("title", "artist", "album", "album_artist"):
            v = getattr(t, field) or ""
            if _MOJIBAKE_RE.search(v):
                problems.append((t, f"{field} looks mis-encoded: {v!r}"))
        if t.track_num and t.track_total and t.track_num > t.track_total:
            problems.append((t, f"track {t.track_num} > track total {t.track_total}"))
        if t.disc_num and t.disc_total and t.disc_num > t.disc_total:
            problems.append((t, f"disc {t.disc_num} > disc total {t.disc_total}"))
        # Suspicious album folder names (class 9): an album that is only an
        # edition marker / punctuation with no real title, or one that
        # sanitizes to the "_" placeholder — the folder shows up as "(Deluxe)"
        # or "_" with no base album name.
        alb = (t.album or "").strip()
        if alb and alb not in seen_bad_albums:
            base = strip_edition_suffixes(alb).strip(" ()[]{}-–—_")
            if not base:
                seen_bad_albums.add(alb)
                problems.append((t, f"suspicious album name {alb!r} (edition marker / punctuation only)"))
            elif sanitize_segment(alb) == "_":
                seen_bad_albums.add(alb)
                problems.append((t, f"album name {alb!r} sanitizes to the '_' placeholder"))
    return problems


def validate_tags(folder_id: int, ctx=None) -> dict:
    """Report tag-health problems without changing anything: missing core
    fields, mojibake-looking values, and track numbers above the declared
    track total (see :func:`tag_problems`)."""
    with session() as s:
        tracks = s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()
    if ctx:
        ctx.phase(
            "Selecting existing files for tag validation",
            item=f"{len(tracks)} indexed track(s)",
        )
    items = [t for t in tracks if Path(t.path).exists()]

    if ctx:
        if items:
            ctx.phase("Checking tags for missing or suspicious values", item=f"{len(items)} track(s)")
        else:
            ctx.phase("No existing track files to validate")
        ctx.progress(0, len(items))
    problems = [f"{Path(t.path).name}: {msg}" for t, msg in tag_problems(items)]
    if ctx:
        ctx.progress(len(items), len(items))
        for line in problems[:100]:
            ctx.log(line)
        ctx.log(f"Checked {len(items)} track(s): {len(problems)} problem(s) — report only")
    log.info("validate_tags(%d): %d problems", folder_id, len(problems))
    return {"checked": len(items), "problems": len(problems)}


# ---------------------------------------------------------------------------
# TTML paragraph-start repair
# ---------------------------------------------------------------------------


def _ttml_target_is_safe(path: Path, root: Path, resolved_root: Path) -> bool:
    """Check a walk target without following symlinks inside the library."""
    try:
        root_abs = Path(os.path.abspath(root))
        path_abs = Path(os.path.abspath(path))
        relative = path_abs.relative_to(root_abs)
        parent = root_abs
        for part in relative.parts[:-1]:
            parent /= part
            mode = parent.lstat().st_mode
            if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
                return False

        before = path_abs.lstat()
        if (
            stat.S_ISLNK(before.st_mode)
            or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
        ):
            return False
        resolved = path_abs.resolve(strict=True)
        if not resolved.is_relative_to(resolved_root):
            return False
        after = resolved.stat()
        return (
            stat.S_ISREG(after.st_mode)
            and after.st_nlink == 1
            and (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _ttml_path_is_excluded(path: Path, cfg) -> bool:
    from .filters import is_path_excluded

    return is_path_excluded(
        path,
        cfg.scan_filter_patterns,
        cfg.scan_exclude_dirs,
        cfg.scan_exclude_files,
    )


def _ttml_track_is_protected(paths: list[Path]) -> bool:
    """Read protection by the current or resolved path while callers hold locks."""
    candidates: set[str] = set()
    for path in paths:
        candidates.add(str(path))
        try:
            candidates.add(str(path.resolve(strict=True)))
        except (OSError, RuntimeError):
            pass
    if not candidates:
        return False
    with session() as s:
        tracks = s.exec(select(Track).where(Track.path.in_(candidates))).all()
    return any(track.protected for track in tracks)


def _same_stem_audio_candidates(sidecar: Path, supported_exts: set[str]) -> list[Path]:
    stem = sidecar.stem.casefold()
    with os.scandir(sidecar.parent) as entries:
        return sorted(
            Path(entry.path)
            for entry in entries
            if Path(entry.name).suffix.lower() in supported_exts
            and Path(entry.name).stem.casefold() == stem
        )


def _read_ttml_sidecar(path: Path) -> tuple[bytes, bool] | None:
    """Read bounded UTF-8 text, retaining an optional UTF-8 BOM."""
    import codecs

    with path.open("rb") as handle:
        raw = handle.read(_MAX_TTML_SIDECAR_BYTES + 1)
    if len(raw) > _MAX_TTML_SIDECAR_BYTES:
        return None
    bom = raw.startswith(codecs.BOM_UTF8)
    try:
        text = raw[len(codecs.BOM_UTF8):].decode("utf-8") if bom else raw.decode("utf-8")
    except UnicodeDecodeError:
        return None

    from ..tagging.lyrics_format import repair_ttml_paragraph_starts

    repaired = repair_ttml_paragraph_starts(text)
    if repaired == text:
        return raw, False
    encoded = (codecs.BOM_UTF8 if bom else b"") + repaired.encode("utf-8")
    if len(encoded) > _MAX_TTML_SIDECAR_BYTES + len(codecs.BOM_UTF8):
        return None
    return encoded, True


def _write_ttml_sidecar(path: Path, data: bytes, ctx=None) -> None:
    from ..tagging.writers._atomic import atomic_inplace

    original_mtime_ns = path.stat().st_mtime_ns
    try:
        with atomic_inplace(path) as temp:
            temp.write_bytes(data)
            mtime_ns = max(time.time_ns(), original_mtime_ns + 1)
            os.utime(temp, ns=(temp.stat().st_atime_ns, mtime_ns))
    except Exception as exc:
        # atomic_inplace can raise during the directory fsync after os.replace.
        # Confirm the visible file before counting that operation as incomplete.
        try:
            with path.open("rb") as handle:
                replaced = handle.read(len(data) + 1) == data
        except OSError:
            replaced = False
        if not replaced:
            raise
        warning = f"Updated {path.name}; write ended with {type(exc).__name__}, readback verified"
        log.warning("TTML repair: %s", warning)
        if ctx:
            ctx.log(warning)


def _repair_ttml_sidecar(
    path: Path, root: Path, resolved_root: Path, supported_exts: set[str], cfg, ctx=None
) -> str:
    initial_candidates = _same_stem_audio_candidates(path, supported_exts)
    with filelock.paths_lock([path, *initial_candidates]):
        if not _ttml_target_is_safe(path, root, resolved_root):
            return "skip"
        if _ttml_path_is_excluded(path, cfg):
            return "skip"

        current_candidates = _same_stem_audio_candidates(path, supported_exts)
        if {str(p) for p in current_candidates} != {str(p) for p in initial_candidates}:
            return "skip"
        for candidate in current_candidates:
            if (
                not _ttml_target_is_safe(candidate, root, resolved_root)
                or _ttml_path_is_excluded(candidate, cfg)
            ):
                return "skip"
        if _ttml_track_is_protected(current_candidates):
            return "skip"

        read_result = _read_ttml_sidecar(path)
        if read_result is None:
            return "skip"
        data, changed = read_result
        if not changed:
            return "unchanged"
        if ctx:
            ctx.check_cancelled()
        _write_ttml_sidecar(path, data, ctx=ctx)
        return "repaired"


def _repair_ttml_audio(
    path: Path, root: Path, resolved_root: Path, cfg, ctx=None
) -> str:
    from ..tagging.partial import repair_embedded_ttml

    with filelock.path_lock(path):
        if (
            not _ttml_target_is_safe(path, root, resolved_root)
            or _ttml_path_is_excluded(path, cfg)
            or _ttml_track_is_protected([path])
        ):
            return "skip"
        if ctx:
            ctx.check_cancelled()
        return "repaired" if repair_embedded_ttml(path) else "unchanged"


def repair_ttml_all_libraries(
    ctx=None, *, folder_id: int | None = None
) -> dict:
    """Repair fingerprinted TTML paragraph starts in one or all library roots."""
    from ..config import settings
    from ..ingest.pipeline import SUPPORTED_EXTS
    from ..tasks import TaskCancelled
    from .filters import is_path_excluded

    # Snapshot DB roots, then release SQLite before any directory walk.
    with session() as s:
        query = select(LibraryFolder)
        if folder_id is not None:
            query = query.where(LibraryFolder.id == folder_id)
        roots = [Path(folder.path) for folder in s.exec(query).all()]

    cfg = settings()
    stats = {
        "scanned": 0,
        "repaired_audio": 0,
        "repaired_sidecars": 0,
        "unchanged": 0,
        "skips": 0,
        "failures": 0,
    }
    if ctx:
        if roots:
            ctx.phase(
                "Scanning library roots for TTML timing issues",
                item=f"{len(roots)} configured root(s)",
            )
        else:
            ctx.phase("No configured library roots for TTML repair")
        ctx.log(f"Checking {len(roots)} configured library root(s) for TTML timing issues.")
        ctx.progress(0)

    def report_failure(message: str) -> None:
        stats["failures"] += 1
        log.warning("TTML repair: %s", message)
        if ctx:
            ctx.log(message)

    accessible = 0
    walked_roots: set[str] = set()
    seen_paths: set[str] = set()
    for root in roots:
        if ctx:
            ctx.check_cancelled()
        root = Path(os.path.abspath(root))
        if ctx:
            ctx.phase("Checking library root for TTML repair", item=root.name)
        try:
            root_stat = root.lstat()
            if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
                raise OSError("not a real directory")
            with os.scandir(root):
                pass
            resolved_root = root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            report_failure(f"Inaccessible library root {root} ({type(exc).__name__})")
            continue

        accessible += 1
        root_key = str(resolved_root)
        if root_key in walked_roots:
            continue
        walked_roots.add(root_key)

        qroot = _quarantine_root(root)
        try:
            qroot_resolved = qroot.resolve()
        except (OSError, RuntimeError) as exc:
            report_failure(f"Could not resolve quarantine root for {root} ({type(exc).__name__})")
            continue
        if resolved_root.is_relative_to(qroot_resolved) or any(
            part.startswith(_QUARANTINE_DIRNAME) for part in resolved_root.parts
        ):
            if ctx:
                ctx.log(f"Skipped library root inside quarantine: {root}")
            continue
        qroot_walk = (
            root / qroot_resolved.relative_to(resolved_root)
            if qroot_resolved.is_relative_to(resolved_root)
            else qroot_resolved
        )
        try:
            root_excluded = is_path_excluded(root, [], cfg.scan_exclude_dirs)
        except (OSError, RuntimeError) as exc:
            report_failure(f"Could not inspect library root {root} ({type(exc).__name__})")
            continue
        if root_excluded:
            if ctx:
                ctx.log(f"Skipped excluded library root: {root}")
            continue

        if ctx:
            ctx.phase("Walking and repairing TTML files", item=root.name)
            ctx.log(f"Scanning {root}")

        def walk_error(exc: OSError) -> None:
            failed_path = Path(exc.filename) if exc.filename else root
            report_failure(
                f"Traversal failed at {failed_path} ({type(exc).__name__})"
            )

        try:
            for dirpath, dirnames, filenames in os.walk(
                root, followlinks=False, onerror=walk_error
            ):
                if ctx:
                    ctx.check_cancelled()
                    ctx.progress(stats["scanned"], item=Path(dirpath).name)
                directory = Path(dirpath)
                keep_dirs: list[str] = []
                for name in sorted(dirnames):
                    child = directory / name
                    try:
                        mode = child.lstat().st_mode
                        if (
                            not stat.S_ISLNK(mode)
                            and stat.S_ISDIR(mode)
                            and not is_path_excluded(
                                child, [], cfg.scan_exclude_dirs
                            )
                        ):
                            keep_dirs.append(name)
                    except FileNotFoundError:
                        continue
                    except (OSError, RuntimeError) as exc:
                        report_failure(
                            f"Could not inspect directory {child} ({type(exc).__name__})"
                        )
                dirnames[:] = keep_dirs
                _skip_trash(directory, dirnames, qroot_walk)

                for name in sorted(filenames):
                    if ctx:
                        ctx.check_cancelled()
                    if name.startswith(".dgtag-"):
                        continue
                    path = directory / name
                    ext = path.suffix.lower()
                    if ext not in SUPPORTED_EXTS and ext != ".ttml":
                        continue
                    lexical_path = str(Path(os.path.abspath(path)))
                    if lexical_path in seen_paths:
                        continue
                    seen_paths.add(lexical_path)
                    stats["scanned"] += 1
                    if ctx:
                        ctx.progress(stats["scanned"], item=path.name)
                    try:
                        if _ttml_path_is_excluded(path, cfg):
                            stats["skips"] += 1
                            continue
                        if ext in SUPPORTED_EXTS:
                            result = _repair_ttml_audio(
                                path, root, resolved_root, cfg, ctx=ctx
                            )
                        else:
                            result = _repair_ttml_sidecar(
                                path, root, resolved_root, SUPPORTED_EXTS, cfg, ctx=ctx
                            )
                        if result == "repaired":
                            stats[
                                "repaired_audio" if ext in SUPPORTED_EXTS
                                else "repaired_sidecars"
                            ] += 1
                            if ctx:
                                ctx.log(f"Repaired TTML: {path}")
                        elif result == "unchanged":
                            stats["unchanged"] += 1
                        else:
                            stats["skips"] += 1
                    except TaskCancelled:
                        raise
                    except Exception as exc:
                        report_failure(
                            f"Could not repair {path} ({type(exc).__name__})"
                        )
        except TaskCancelled:
            raise
        except Exception as exc:
            report_failure(f"Traversal failed at {root} ({type(exc).__name__})")

    if not accessible:
        raise OSError("No configured library root is accessible")

    if ctx and not stats["scanned"]:
        ctx.phase("No eligible audio files or TTML sidecars found to repair")
    summary = (
        f"TTML repair finished — scanned {stats['scanned']}, "
        f"repaired {stats['repaired_audio']} audio file(s) and "
        f"{stats['repaired_sidecars']} sidecar(s), "
        f"{stats['unchanged']} unchanged, {stats['skips']} skipped, "
        f"{stats['failures']} failure(s)"
    )
    log.info("%s", summary)
    if ctx:
        ctx.log(summary)
    return stats


def repair_ttml_for_folder(folder_id: int, ctx=None) -> dict:
    return repair_ttml_all_libraries(ctx=ctx, folder_id=folder_id)


# ---------------------------------------------------------------------------
# Action registry — single source of truth for the per-folder buttons on the
# Library page. Deliberately small: the ONE tagging pass is the ingest
# pipeline ("Retag" = bulk.enqueue_folder), everything here is either a
# single-field in-place backfill, a report, or the cleanup. The old batch
# compositions (Organize/Re-tag/Nuclear) and structural repair actions
# (fix_album_splits, unify_artist_folders, check_album_consistency,
# fix_disc_folders, normalize_filenames, reidentify) are gone — album-first
# identification and safe destination resolution in the pipeline made them
# redundant, and their unattended file-moving is how libraries got wrecked.
# ---------------------------------------------------------------------------

LIBRARY_ACTIONS: dict[str, tuple[str, str, Any]] = {
    "extract_covers": (
        "Extract embedded covers",
        "Write each album's embedded cover art out as cover.jpg in the album folder (only if none exists).",
        extract_embedded_covers),
    "fetch_covers": (
        "Fetch cover art",
        "Fetch missing cover art from the Cover Art Archive for tracks with a MusicBrainz album ID.",
        fetch_covers_for_folder),
    "fetch_lyrics": (
        "Fetch lyrics",
        "Fetch the best enabled LiriQo lyric tier (with selected fallbacks) and embed it. Does not re-identify tracks.",
        fetch_lyrics_for_folder),
    "tag_advisories": (
        "Tag advisories",
        "Re-run the explicit-content classifier on embedded lyrics and update the advisory flag.",
        tag_advisories_for_folder),
    "fix_genres": (
        "Fix genres",
        "Backfill missing genres from MusicBrainz community tags (recording, then release-group) "
        "for tracks that have none. Only fills empty genres; never overwrites an existing one.",
        fix_genres_for_folder),
    "replaygain": (
        "Recompute ReplayGain",
        "Compute ReplayGain album + track tags per album using rsgain or loudgain (skips if neither is installed).",
        recompute_replaygain),
    "repair_ttml": (
        "Repair TTML timing",
        "Repair confidently fingerprinted paragraph starts in embedded TTML and sidecars in this folder.",
        repair_ttml_for_folder),
    "verify_integrity": (
        "Verify file integrity",
        "Read every audio file via mutagen and report any that fail to decode.",
        verify_integrity),
    "validate_tags": (
        "Validate tags",
        "Report missing core tags, mis-encoded text and impossible track/disc numbers. Report only.",
        validate_tags),
    "find_duplicates": (
        "Find duplicates",
        "Report likely duplicate tracks by MusicBrainz ID and matching artist/title/duration. Report only.",
        find_duplicates),
    "prune": (
        "Prune junk & empty folders",
        "Delete OS litter (Thumbs.db, .DS_Store, *.tmp …) and completely empty folders. Audio is never touched.",
        prune_library),
    "cleanup": (
        "Cleanup (report)",
        "Report edition-suffix twin album folders (X / X - Single / X (Deluxe)), duplicate "
        "cover art and dead folders. Report only — the apply variant on the Library page merges "
        "twins and quarantines leftovers into the trash folder; nothing is ever deleted.",
        cleanup_library),
    "find_missing_tracks": (
        "Find missing tracks",
        "Compare each album's local track count to MusicBrainz and list incomplete albums on the Completions page.",
        find_missing_tracks),
    "scan_health": (
        "Scan health (covers/genres)",
        "Snapshot which files lack a genre or any cover art (embedded or cover.jpg) "
        "for the Completions page. Read-only; nothing is changed.",
        scan_health),
}
