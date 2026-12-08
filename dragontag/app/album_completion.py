"""Conservative, opt-in acquisition of known missing MusicBrainz release slots."""
from __future__ import annotations

import math
import os
import re
import stat
import tempfile
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import mutagen
from requests import HTTPError
from sqlmodel import select

from . import tasks
from .config import env, settings
from .db import session
from .library.filters import ALBUM_COMPLETION_SUBDIR
from .models import IncompleteAlbum, Job, JobStatus, LibraryFolder, Track
from .slskd import SlskdClient
from .timeutil import now_utc

KIND = "album_completion"
STAGING_SUBDIR = DOWNLOAD_SUBDIR = ALBUM_COMPLETION_SUBDIR
DOWNLOAD_TIMEOUT_SECONDS = 6 * 60 * 60
MIN_LOSSY_BITRATE = 256_000
MAX_DOWNLOAD_BYTES = 1_000_000_000


def configured() -> bool:
    cfg = env()
    try:
        parsed = urlsplit(cfg.slskd_url)
        return bool(
            cfg.album_completion_enabled
            and parsed.scheme in {"http", "https"}
            and parsed.netloc
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and cfg.resolve_slskd_api_key()
            and cfg.slskd_downloads_path
            and cfg.slskd_downloads_path.is_dir()
            and os.access(cfg.slskd_downloads_path, os.R_OK | os.X_OK)
            and cfg.staging_path
            and cfg.staging_path.is_dir()
            and os.access(cfg.staging_path, os.W_OK | os.X_OK)
        )
    except (OSError, ValueError):
        return False


def _client() -> SlskdClient:
    cfg = env()
    parsed = urlsplit(cfg.slskd_url)
    api_key = cfg.resolve_slskd_api_key()
    if (
        not cfg.album_completion_enabled
        or parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not api_key
        or not cfg.slskd_downloads_path
        or not cfg.staging_path
    ):
        raise RuntimeError("Album completion is not fully configured")
    if not cfg.slskd_downloads_path.is_dir() or not os.access(
        cfg.slskd_downloads_path, os.R_OK | os.X_OK
    ):
        raise OSError("readable slskd Downloads mount is unavailable")
    if not cfg.staging_path.is_dir() or not os.access(
        cfg.staging_path, os.W_OK | os.X_OK
    ):
        raise OSError("writable album-completion staging mount is unavailable")
    return SlskdClient(
        cfg.slskd_url, api_key, timeout=settings().network_timeout_seconds
    )


def _tokens(value: str | None) -> list[str]:
    text = unicodedata.normalize("NFKD", value or "").casefold()
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[^\W_]+", text, flags=re.UNICODE)


def _contains_phrase(haystack: list[str], needle: list[str]) -> bool:
    return bool(needle) and any(
        haystack[i:i + len(needle)] == needle
        for i in range(len(haystack) - len(needle) + 1)
    )


def _rate_bps(value) -> int:
    try:
        rate = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return rate * 1000 if 0 < rate < 2000 else rate


def _candidate_file(response: dict, item: dict, slot: dict) -> dict | None:
    filename = item.get("filename")
    extension = Path(str(filename or "").replace("\\", "/")).suffix.casefold()
    if not isinstance(filename, str) or extension not in {".flac", ".wav", ".mp3", ".m4a"}:
        return None
    if item.get("isLocked") or item.get("is_locked"):
        return None
    try:
        size = int(item["size"])
        length = float(item["length"])
    except (KeyError, TypeError, ValueError):
        return None
    duration_ms = slot.get("duration_ms")
    if size <= 0 or size > MAX_DOWNLOAD_BYTES or not duration_ms:
        return None
    if not math.isfinite(length) or length <= 0 or abs(length - duration_ms / 1000) > 3:
        return None

    remote_path = Path(filename.replace("\\", "/"))
    path_tokens = _tokens(str(remote_path))
    title = _tokens(slot.get("title"))
    stem = _tokens(re.sub(r"^\d{1,3}[\s._-]+", "", remote_path.stem))
    if slot.get("album") and not _contains_phrase(path_tokens, _tokens(slot["album"])):
        return None
    artists = [_tokens(artist) for artist in slot.get("credited_artists") or []]
    if not title or not any(
        _contains_phrase(path_tokens, artist)
        and (stem in (title, artist + title) or _tokens(remote_path.stem) == title)
        for artist in artists
    ):
        return None

    bitrate = _rate_bps(item.get("bitRate", item.get("bitrate")))
    if extension in {".mp3", ".m4a"} and bitrate < MIN_LOSSY_BITRATE:
        return None
    username = response.get("username")
    if not isinstance(username, str) or not username.strip():
        return None
    return {
        "username": username,
        "filename": filename,
        "size": size,
        "length": length,
        "bitrate": bitrate,
        "extension": extension,
    }


def choose_source(responses: list[dict], slot: dict) -> dict | None:
    """Choose only a unique title/artist/duration/quality-qualified source."""
    matches: dict[tuple[str, str], dict] = {}
    for response in responses:
        if not isinstance(response, dict):
            continue
        for item in response.get("files") or []:
            if not isinstance(item, dict):
                continue
            candidate = _candidate_file(response, item, slot)
            if candidate:
                matches[(candidate["username"], candidate["filename"])] = candidate
    return next(iter(matches.values())) if len(matches) == 1 else None


def _slot_key(slot: dict) -> str:
    return f"{int(slot['medium_position']):03d}-{int(slot['track_position']):03d}"


def _job_state(job_id: int) -> dict:
    with session() as s:
        job = s.get(Job, job_id)
        previous = s.exec(
            select(Job).where(
                Job.kind == KIND, Job.source_path == job.source_path, Job.id < job_id,
            ).order_by(Job.id.desc())
        ).first()
        state = (previous.candidates_json or {}).get("album_completion", {}) if previous else {}
        return dict(state)


def _save_job_state(job_id: int, state: dict) -> None:
    with session() as s:
        job = s.get(Job, job_id)
        if not job:
            return
        payload = dict(job.candidates_json or {})
        payload["album_completion"] = state
        job.candidates_json = payload
        job.updated_at = now_utc()
        s.add(job)
        s.commit()


def queue(folder_id: int, release_id: str, album: str) -> int:
    """Queue one release completion and deduplicate concurrent clicks."""
    if not configured():
        raise RuntimeError("Album completion is disabled or not configured")
    key = f"album:{folder_id}:{release_id}"
    return tasks.run_task(
        KIND,
        f"Complete album ({album or release_id})",
        lambda ctx: run(folder_id, release_id, ctx),
        source_path=key,
        deduplicate=True,
    )


def _safe_directory(root: Path, parts: tuple[str, ...], *, create: bool = False) -> Path:
    if any(part in {"", ".", ".."} or "/" in part or "\\" in part for part in parts):
        raise ValueError("Unsafe album-completion path")
    root = root.resolve(strict=True)
    current = root
    for part in parts:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            if not create:
                raise
            current.mkdir(exist_ok=True)
            mode = current.lstat().st_mode
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise OSError(f"Unsafe album-completion directory: {current}")
    if not current.resolve(strict=True).is_relative_to(root):
        raise OSError("Album-completion path escaped its configured mount")
    return current


def _audio_quality(path: Path, expected_duration: float) -> tuple[bool, str]:
    if path.suffix.casefold() not in {".flac", ".wav", ".mp3", ".m4a"}:
        return False, "unsupported audio format"
    try:
        audio = mutagen.File(str(path), easy=False)
        info = audio.info if audio is not None else None
        duration = float(info.length) if info and info.length is not None else 0.0
        bitrate = int(getattr(info, "bitrate", 0) or 0) if info else 0
    except Exception as exc:
        return False, f"audio header could not be read ({type(exc).__name__})"
    if info is None or not math.isfinite(duration) or duration <= 0:
        return False, "audio header or duration is unavailable"
    expected_module = {
        ".flac": "mutagen.flac",
        ".wav": "mutagen.wave",
        ".mp3": "mutagen.mp3",
        ".m4a": "mutagen.mp4",
    }[path.suffix.casefold()]
    if not type(audio).__module__.startswith(expected_module):
        return False, "file contents do not match the audio extension"
    if abs(duration - expected_duration) > 3:
        return False, f"duration differs by more than 3 seconds ({duration:.1f}s)"
    codec = str(getattr(info, "codec", "") or "").casefold()
    if (
        path.suffix.casefold() in {".mp3", ".m4a"}
        and "alac" not in codec
        and bitrate < MIN_LOSSY_BITRATE
    ):
        return False, f"lossy bitrate is below {MIN_LOSSY_BITRATE // 1000} kbps"
    return True, ""


def _single_completed_file(
    downloads_root: Path, destination: str, expected_size: int
) -> Path | None:
    try:
        directory = _safe_directory(downloads_root, tuple(destination.split("/")))
    except FileNotFoundError:
        return None
    entries = list(directory.iterdir())
    files = []
    for path in entries:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
            raise OSError("slskd completion folder contains an unexpected entry")
        if path.stat().st_nlink != 1:
            raise OSError("slskd completed file has unexpected hard links")
        files.append(path)
    if not files or (len(files) == 1 and files[0].stat().st_size < expected_size):
        return None
    if len(files) != 1 or files[0].stat().st_size != expected_size:
        raise OSError("slskd completed folder does not match the selected download")
    return files[0]


def _stage_copy(
    source: Path,
    staging_root: Path,
    release_id: str,
    slot: dict,
    batch_id: str,
    expected_duration: float,
    expected_size: int,
    ctx=None,
) -> Path:
    target_dir = _safe_directory(
        staging_root,
        (
            STAGING_SUBDIR,
            str(UUID(release_id)),
            _slot_key(slot),
        ),
        create=True,
    )
    target = target_dir / f"{UUID(batch_id)}{source.suffix.casefold()}"
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Refusing to overwrite staged audio: {target}")
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target_dir, prefix=".stage-", suffix=source.suffix.casefold(),
            delete=False,
        ) as temp:
            temp_name = Path(temp.name)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(source, flags), "rb") as incoming:
                before = os.fstat(incoming.fileno())
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before.st_nlink != 1
                    or before.st_size != expected_size
                ):
                    raise OSError("completed file does not match slskd's transfer record")
                remaining = expected_size
                while remaining and (chunk := incoming.read(min(remaining, 1024 * 1024))):
                    if ctx:
                        ctx.check_cancelled()
                    temp.write(chunk)
                    remaining -= len(chunk)
                after = os.fstat(incoming.fileno())
            temp.flush()
            os.fsync(temp.fileno())
        if (
            before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or temp_name.stat().st_size != expected_size
        ):
            raise OSError("completed download changed while staging")
        good, reason = _audio_quality(temp_name, expected_duration)
        if not good:
            raise ValueError(f"staged file failed the audio quality gate: {reason}")
        if ctx:
            ctx.check_cancelled()
        os.link(temp_name, target)
        return target
    finally:
        if temp_name:
            temp_name.unlink(missing_ok=True)


def _existing_stage(
    staging_root: Path, release_id: str, slot: dict, expected_duration: float,
    batch_id: str, source: dict,
) -> Path | None:
    try:
        directory = _safe_directory(
            staging_root,
            (STAGING_SUBDIR, str(UUID(release_id)), _slot_key(slot)),
        )
    except FileNotFoundError:
        return None
    path = directory / f"{UUID(batch_id)}{source['extension']}"
    try:
        details = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(details.st_mode) or details.st_size != source["size"]:
        raise OSError("Saved staging file does not match its transfer")
    good, reason = _audio_quality(path, expected_duration)
    if not good:
        raise ValueError(f"Existing staged file failed the quality gate: {reason}")
    return path


def _transfer_outcome(transfer: dict) -> str:
    state = transfer.get("state")
    if isinstance(state, int):
        if state == 48:  # Completed | Succeeded in slskd 0.26.2
            return "success"
        if state in {16, 80, 144, 272, 528, 1040}:  # Completed | terminal failure
            return "failed"
        return "pending"
    name = str(state or "").casefold()
    if "succeeded" in name and "completed" in name:
        return "success"
    if any(term in name for term in (
        "cancelled", "canceled", "timedout", "timed out", "errored",
        "rejected", "aborted", "failed", "completed",
    )):
        return "failed"
    return "pending"


def _wait_batch(
    client: SlskdClient, batch_id: str, source: dict, downloads_root: Path,
    destination: str, ctx, current: int, item: str,
) -> Path:
    ctx.phase("Waiting for slskd transfer", item=item)
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT_SECONDS
    publish_deadline = None
    while time.monotonic() < deadline:
        ctx.check_cancelled()
        batch = client.get_batch(batch_id)
        transfers = batch.get("transfers") or []
        if len(transfers) > 1:
            raise RuntimeError("slskd batch contains unexpected extra files")
        if not transfers:
            raise RuntimeError("slskd batch contains no transfer")
        if any(transfers[0].get(field) != source[field] for field in ("username", "filename", "size")):
            raise RuntimeError("slskd batch does not match the selected file")
        outcome = _transfer_outcome(transfers[0])
        if outcome == "success":
            path = _single_completed_file(downloads_root, destination, source["size"])
            if path is not None:
                return path
            # slskd persists Succeeded before moving the file into Downloads.
            if publish_deadline is None:
                publish_deadline = time.monotonic() + 30
            if time.monotonic() >= publish_deadline:
                raise TimeoutError("slskd did not publish the completed file to Downloads")
        if outcome == "failed":
            raise RuntimeError(
                f"slskd transfer failed: {transfers[0].get('exception') or 'unknown error'}"
            )
        ctx.progress(current, item=item)
        time.sleep(2)
    raise TimeoutError("slskd download did not complete within 6 hours")


def _slot_is_missing(album: IncompleteAlbum, release_track_id: str) -> bool:
    from .library.actions import _mark_release_occupancy

    with session() as s:
        folder = s.get(LibraryFolder, album.library_folder_id)
        tracks = s.exec(select(Track).where(
            Track.library_folder_id == album.library_folder_id,
            Track.mb_album_id == album.mb_album_id,
        )).all()
    if not folder or not folder.enabled or not tracks:
        return False
    slots = _mark_release_occupancy(
        [dict(slot) for slot in album.release_tracks_json], tracks, True, Path(folder.path),
    )
    return any(
        slot["release_track_mbid"] == release_track_id and slot["status"] == "missing"
        for slot in slots
    )


def run(folder_id: int, release_id: str, ctx) -> dict:
    """Refresh the exact release inventory, acquire only definite missing slots."""
    from .library.actions import find_missing_tracks
    from .ingest import pipeline

    cfg = env()
    downloads_root = cfg.slskd_downloads_path
    staging_root = cfg.staging_path
    state = _job_state(ctx.job_id)
    if state.get("release_id") != release_id or state.get("folder_id") != folder_id:
        state = {"release_id": release_id, "folder_id": folder_id, "slots": {}}
    _save_job_state(ctx.job_id, state)
    client = _client()
    slot_states = dict(state.get("slots") or {})
    try:
        with session() as s:
            folder = s.get(LibraryFolder, folder_id)
            if not folder or not folder.enabled:
                raise RuntimeError("The selected library folder is unavailable or disabled")
        ctx.phase("Refreshing MusicBrainz release inventory")
        find_missing_tracks(folder_id, ctx=ctx, release_id=release_id)
        ctx.check_cancelled()
        with session() as s:
            album = s.exec(
                select(IncompleteAlbum).where(
                    IncompleteAlbum.library_folder_id == folder_id,
                    IncompleteAlbum.mb_album_id == release_id,
                )
            ).first()
        if not album:
            ctx.log("No incomplete release remains in this folder.")
            return {"queued": 0, "skipped": 0}
        if album.stale or not album.inventory_complete or not album.release_tracks_json:
            raise RuntimeError("Release inventory is stale or incomplete; refresh before completion")

        slots = [
            slot for slot in album.release_tracks_json
            if slot.get("status") == "missing"
        ]
        if not slots:
            ctx.log("No definite missing release slots remain.")
            return {"queued": 0, "skipped": 0}
        queued = skipped = 0
        ctx.progress(0, len(slots))

        for index, slot in enumerate(slots, start=1):
            ctx.check_cancelled()
            slot = {**slot, "album": slot.get("release_title") or album.album}
            key = _slot_key(slot)
            item_label = f"{slot.get('title') or key} ({key})"
            ctx.progress(index - 1, len(slots), item=item_label)
            recording_id = slot.get("recording_mbid")
            release_track_id = slot.get("release_track_mbid")
            duration = (slot.get("duration_ms") or 0) / 1000
            if not recording_id or not release_track_id or duration <= 0:
                ctx.log(f"Skipped {item_label}: release slot lacks a unique recording ID or duration.")
                skipped += 1
                continue
            if not _slot_is_missing(album, release_track_id):
                ctx.log(f"Skipped {item_label}: the local release slot is no longer definitely missing.")
                skipped += 1
                continue

            slot_state = dict(slot_states.get(release_track_id) or {})
            slot_state.update({
                "medium_position": slot["medium_position"],
                "track_position": slot["track_position"],
                "title": slot.get("title"),
                "artist": (slot.get("credited_artists") or [None])[0],
                "album": album.album,
            })
            if slot_state.get("ingest_job_id"):
                with session() as s:
                    ingest_job = s.get(Job, slot_state["ingest_job_id"])
                    if ingest_job and ingest_job.status != JobStatus.error:
                        ctx.log(
                            f"Skipped {item_label}: already handed to ingest "
                            f"(job {ingest_job.id}, {ingest_job.status.value})."
                        )
                        skipped += 1
                        continue
                    if not ingest_job and slot_state.get("status") == "queued":
                        ctx.log(
                            f"Skipped {item_label}: its ingest job was cleared; "
                            "refresh the album report before retrying."
                        )
                        skipped += 1
                        continue
            batch_id = slot_state.get("batch_id")
            search_id = slot_state.get("search_id")
            source = slot_state.get("source")
            if source:
                source = _candidate_file(
                    {"username": source.get("username")},
                    {
                        "filename": source.get("filename"),
                        "size": source.get("size"),
                        "length": source.get("length"),
                        "bitRate": source.get("bitrate"),
                    },
                    slot,
                )
                if source is None:
                    raise RuntimeError("Saved slskd source no longer passes the quality gates")
            if batch_id and source is None:
                raise RuntimeError("Saved slskd batch is missing its selected source")
            prior_path = (
                _existing_stage(staging_root, release_id, slot, duration, batch_id, source)
                if batch_id else None
            )
            if prior_path:
                ctx.phase("Reusing validated staged audio", item=item_label)
                job = pipeline.enqueue(prior_path, pinned_candidate=_pinned(album, slot, score=0.90))
                slot_state.update(ingest_job_id=job.id, status="queued")
                slot_states[release_track_id] = slot_state
                state["slots"] = slot_states
                _save_job_state(ctx.job_id, state)
                pipeline.submit(job.id)
                queued += 1
                ctx.log(f"Reused staged audio and queued exact release slot {key}.")
                continue
            batch = None
            batch_missing = False
            if batch_id:
                try:
                    batch = client.get_batch(batch_id)
                except HTTPError as exc:
                    if exc.response is None or exc.response.status_code != 404:
                        raise
                    batch_missing = True
            if batch_id and batch is not None:
                transfers = batch.get("transfers") or []
                if not transfers or _transfer_outcome(transfers[0]) == "failed":
                    slot_state = {
                        "medium_position": slot["medium_position"],
                        "track_position": slot["track_position"],
                        "title": slot.get("title"),
                        "artist": (slot.get("credited_artists") or [None])[0],
                        "album": album.album,
                    }
                    batch_id = search_id = None
                    source = None
                    batch = None
                    batch_missing = False
            elif batch_missing:
                # A deleted slskd batch may have left a completed file behind;
                # never reuse its destination and risk an overwrite.
                batch_id = None

            if source is None:
                ctx.phase("Searching for a matching audio source", item=item_label)
                if search_id:
                    try:
                        responses = client.search_responses(search_id, ctx)
                    except HTTPError as exc:
                        if exc.response is None or exc.response.status_code != 404:
                            raise
                        search_id = None
                if not search_id:
                    query_artist = slot_state.get("artist")
                    query_title = slot.get("title")
                    if not query_artist or not query_title:
                        ctx.log(f"Skipped {item_label}: title or artist is unavailable.")
                        skipped += 1
                        continue
                    search_id = client.start_search(
                        f"{query_artist} {slot.get('album') or ''} {query_title}"
                    )
                    slot_state["search_id"] = search_id
                    slot_states[release_track_id] = slot_state
                    state["slots"] = slot_states
                    _save_job_state(ctx.job_id, state)
                    responses = client.search_responses(search_id, ctx)
                source = choose_source(responses, slot)
                if not source:
                    slot_state.pop("search_id", None)
                    slot_state["status"] = "no_unique_source"
                    slot_states[release_track_id] = slot_state
                    state["slots"] = slot_states
                    _save_job_state(ctx.job_id, state)
                    ctx.log(
                        f"Skipped {item_label}: no unique source met the exact title, artist, "
                        "album, duration, and quality gates."
                    )
                    skipped += 1
                    continue

            if not batch_id:
                batch_id = str(uuid4())
            destination = f"{DOWNLOAD_SUBDIR}/{UUID(batch_id)}"
            slot_state["destination"] = destination
            if batch is None or batch_missing:
                slot_state.update({
                    "search_id": search_id,
                    "batch_id": batch_id,
                    "destination": destination,
                    "source": source,
                    "status": "downloading",
                })
                slot_states[release_track_id] = slot_state
                state["slots"] = slot_states
                _save_job_state(ctx.job_id, state)
                try:
                    ctx.phase("Requesting audio download", item=item_label)
                    result = client.enqueue_download(
                        username=source["username"],
                        filename=source["filename"],
                        size=source["size"],
                        search_id=search_id,
                        batch_id=batch_id,
                        destination=destination,
                    )
                    if result and result.get("failures"):
                        raise RuntimeError(
                            f"slskd rejected the file: {result['failures']}"
                        )
                except HTTPError as exc:
                    if exc.response is None or exc.response.status_code != 409:
                        raise
                    client.get_batch(batch_id)

            try:
                completed_file = _wait_batch(
                    client, batch_id, source, downloads_root, destination, ctx,
                    index - 1, item_label,
                )
            except tasks.TaskCancelled:
                try:
                    transfer = (client.get_batch(batch_id).get("transfers") or [])[0]
                    client.cancel_download(transfer["username"], transfer["id"])
                except Exception as exc:
                    ctx.log(f"Could not cancel slskd transfer: {exc}")
                raise
            ctx.check_cancelled()
            if completed_file.suffix.casefold() != source["extension"]:
                raise OSError("completed file extension differs from the selected source")
            ctx.phase("Validating and staging downloaded audio", item=item_label)
            staged = _stage_copy(
                completed_file,
                staging_root,
                release_id,
                slot,
                batch_id,
                duration,
                source["size"],
                ctx,
            )
            ctx.check_cancelled()
            if not _slot_is_missing(album, release_track_id):
                ctx.log(f"Skipped {item_label}: the local release changed during the download.")
                skipped += 1
                continue
            pinned = _pinned(album, slot, score=0.90)
            ctx.phase("Queueing verified audio for ingest", item=item_label)
            job = pipeline.enqueue(staged, pinned_candidate=pinned)
            slot_state.update({
                "staged_path": str(staged),
                "ingest_job_id": job.id,
                "status": "queued",
            })
            slot_states[release_track_id] = slot_state
            state["slots"] = slot_states
            _save_job_state(ctx.job_id, state)
            pipeline.submit(job.id)
            queued += 1
            ctx.log(f"Downloaded and queued exact release slot {key}.")

        ctx.progress(len(slots), len(slots))
        ctx.log(f"Album completion queued {queued} track(s); {skipped} slot(s) were skipped.")
        return {"queued": queued, "skipped": skipped}
    finally:
        client.http.close()


def _pinned(album: IncompleteAlbum, slot: dict, *, score: float) -> dict:
    return {
        "release_id": album.mb_album_id,
        "library_folder_id": album.library_folder_id,
        "recording_id": slot["recording_mbid"],
        "release_track_id": slot["release_track_mbid"],
        "medium_position": slot["medium_position"],
        "track_position": slot["track_position"],
        "title": slot.get("title"),
        "artist": (slot.get("credited_artists") or [None])[0],
        "album": album.album,
        "score": score,
    }
