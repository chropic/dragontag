"""Per-file pipeline: identify → tag → move.

State for each in-flight file lives in a ``Job`` row (see ``models.py``).
The pipeline runs in one background worker thread that reads durable queued
jobs from SQLite. Submission is only a wake-up hint, so a full in-memory queue
cannot stall uploads or strand work.

Two key control-flow branches:

* **Auto-apply path** — score ≥ threshold, MB had a primary-type. Tags are
  written, file is moved, status → ``done``.
* **Review path** — anything else (low score, no MB match, missing
  RELEASETYPE, destination conflict). Status → ``needs_review`` with a
  ``ReviewReason``; the UI presents the right buttons for that reason.
"""
from __future__ import annotations

import logging
import threading
import traceback
from pathlib import Path

import requests
from sqlmodel import Session, select

from ..config import env, settings
from ..backup import operation_lock
from ..db import session
from ..identify import acoustid as acid
from ..identify import existing_tags, filename_parse
from ..identify import musicbrainz as mbq
from ..identify.scoring import score_candidate
from ..library import filelock
from ..library.duplicates import find_duplicate_tracks
from ..library.mover import move, move_lyric_sidecar, write_cover_jpg
from ..library.paths import DestinationUnresolved, DestinationUnsafe, build_destination
from ..library.filters import is_acquisition_input
from ..models import FileChange, Job, JobStatus, ReviewReason, Track, append_job_log
from ..tagging import snapshot
from ..tagging.coverart import fetch_for_release, fetch_for_release_group, find_local_cover
from ..tagging.schema import TrackTags
from ..tagging.writers import write_tags
from ..timeutil import now_utc

log = logging.getLogger(__name__)

# Anything outside this whitelist is ignored by the watcher and rejected at
# write time. Kept in lock-step with the dispatch table in
# ``tagging/writers/__init__.py``.
SUPPORTED_EXTS = {".flac", ".mp3", ".wav", ".m4a", ".mp4"}


# ---------------------------------------------------------------------------
# Job creation
# ---------------------------------------------------------------------------


_ACTIVE_STATUSES = [
    JobStatus.queued,
    JobStatus.identifying,
    JobStatus.tagging,
    JobStatus.moving,
    # A job sitting in needs_review still "owns" its source file (the user
    # hasn't resolved it yet); without this a re-touch of the same path (e.g.
    # the watcher firing again on a slow rewrite) spawns a second job that
    # races the pending review for the same physical file.
    JobStatus.needs_review,
]

# Statuses ``process()`` is actually willing to run. Guards against a job
# being submitted twice for the same id (or submitted after it's already
# moved on to needs_review/done/error) and re-running the pipeline on a file
# another thread/job may already be touching.
_PROCESSABLE_STATUSES = {
    JobStatus.queued,
    JobStatus.identifying,
    JobStatus.tagging,
    JobStatus.moving,
}

# Serializes the dedup check-then-insert in ``enqueue`` so the watcher thread
# and an HTTP/bulk thread can't both miss the existing-job check and create two
# jobs for the same path.
_enqueue_lock = threading.Lock()


def enqueue(
    path: Path,
    *,
    dry_run: bool | None = None,
    requeue_reviews: bool = False,
    group_key: str | None = None,
    manual_selection: bool = False,
    pinned_candidate: dict | None = None,
) -> Job:
    """Persist a ``Job`` and return it. Call :func:`submit` to wake the feeder.

    ``dry_run`` is a per-job override: ``None`` follows the global
    ``settings().dry_run``; ``True``/``False`` is an explicit choice for this
    job only (the Library page checkboxes) and never touches the global flag.

    Deduplicates by source path: if an active job already exists for this path
    it is returned as-is, preventing double-processing when the watcher fires
    on a file that was just saved by the upload handler.

    ``requeue_reviews`` controls what a dedup hit on a ``needs_review`` job
    means. Explicit re-tag callers (bulk/batch) pass ``True`` so the stuck job
    is reset to ``queued`` and actually reprocessed — otherwise it would be
    counted as "queued" but silently skipped by ``process()``. The watcher and
    upload paths keep the default ``False``: a re-fired filesystem event must
    not discard a review the user hasn't resolved yet.

    ``group_key`` marks this job as part of an album group (see
    ``ingest/album.py``): jobs sharing a key are identified against ONE
    elected MusicBrainz release so their release-level tags can't drift
    apart. ``None`` keeps the per-track path.
    """
    with operation_lock(), _enqueue_lock, session() as s:
        job = _stage_job(
            s, path, dry_run=dry_run, requeue_reviews=requeue_reviews,
            group_key=group_key, manual_selection=manual_selection,
            pinned_candidate=pinned_candidate,
        )
        s.commit()
        s.refresh(job)
        return job


def enqueue_directory(
    paths: list[Path], *, dry_run: bool | None, group_key: str | None, ctx=None,
) -> list[int]:
    """Publish a manual re-tag directory as one transaction."""
    with filelock.paths_lock(paths), operation_lock(), _enqueue_lock, session() as s:
        jobs = []
        for path in paths:
            if ctx:
                ctx.check_cancelled()
            if is_track_protected(s, path):
                log.info("bulk: skipped protected track %s", path)
                continue
            jobs.append(_stage_job(
                s, path, dry_run=dry_run, requeue_reviews=True,
                group_key=group_key, manual_selection=True,
            ))
        if ctx:
            ctx.check_cancelled()
        s.flush()
        ids = [job.id for job in jobs]
        s.commit()
        return ids


def _stage_job(
    s: Session, path: Path, *, dry_run: bool | None, requeue_reviews: bool,
    group_key: str | None, manual_selection: bool,
    pinned_candidate: dict | None = None,
) -> Job:
    existing = s.exec(
        select(Job).where(
            Job.source_path == str(path),
            Job.status.in_(_ACTIVE_STATUSES),
        )
    ).first()
    if existing:
        if pinned_candidate and (existing.candidates_json or {}).get("pinned") != pinned_candidate:
            raise ValueError("Staging path already belongs to a different ingest job")
        if requeue_reviews and existing.status == JobStatus.needs_review:
            _set(
                existing,
                status=JobStatus.queued,
                review_reason=None,
                error=None,
                dry_run_override=dry_run,
                group_key=group_key,
                manual_selection=manual_selection,
            )
            s.add(existing)
            if group_key:
                from . import album as album_grouping
                album_grouping.invalidate(group_key)
        return existing
    job = Job(
        source_path=str(path),
        original_name=path.name,
        status=JobStatus.queued,
        dry_run_override=dry_run,
        group_key=group_key,
        manual_selection=manual_selection,
    )
    if pinned_candidate is not None:
        job.candidates_json = {"pinned": dict(pinned_candidate)}
    s.add(job)
    return job


# ---------------------------------------------------------------------------
# Pipeline mechanics
# ---------------------------------------------------------------------------


# Candidates whose score is within this margin of the top score are treated
# as equally plausible identifications, and the release among them is chosen
# by _release_pref_key instead of raw score order. Without this, near-tied
# editions of one album (scores differing by noise in the title/duration
# similarity) get picked per-track, scattering an album's tracks across
# several MUSICBRAINZ_ALBUMIDs — the main cause of album splitting.
_CONSENSUS_EPSILON = 0.05


def _existing_release_for_group(rg_id: str | None) -> str | None:
    """The library's majority ``mb_album_id`` for a release group, or None.

    Lets a new track of an album we already hold land on the same release its
    siblings used, instead of whichever edition scored a hair higher today.
    """
    if not rg_id:
        return None
    from collections import Counter
    from ..models import Track
    with session() as s:
        rows = s.exec(
            select(Track.mb_album_id).where(
                Track.mb_release_group_id == rg_id,
                Track.mb_album_id.is_not(None),
            )
        ).all()
    if not rows:
        return None
    counts = Counter(rows)
    best = max(counts.values())
    # Deterministic on ties so two concurrent ingests can't flip-flop.
    return sorted(rid for rid, c in counts.items() if c == best)[0]


def _select_candidate(scored: list[tuple]) -> tuple:
    """Pick the (total, breakdown, candidate) entry to auto-apply.

    ``scored`` is sorted best-first. Among the near-tied head of the list
    (within ``_CONSENSUS_EPSILON``), prefer — in order — an Official release,
    the release the library already uses for this release group, the edition
    with the most tracks, then the lexicographically smallest release id.
    """
    top_total = scored[0][0]
    near = [e for e in scored if top_total - e[0] <= _CONSENSUS_EPSILON]
    if len(near) == 1:
        return scored[0]

    existing_cache: dict[str, str | None] = {}

    def existing_for(rg_id: str | None) -> str | None:
        if not rg_id:
            return None
        if rg_id not in existing_cache:
            existing_cache[rg_id] = _existing_release_for_group(rg_id)
        return existing_cache[rg_id]

    def pref(entry: tuple):
        _, _, c = entry
        rel = c.raw_release or {}
        official = rel.get("status") == "Official"
        rg_id = (rel.get("release-group") or {}).get("id")
        matches_library = c.release_id == existing_for(rg_id)
        try:
            track_count = int(rel.get("track-count") or 0)
        except (TypeError, ValueError):
            track_count = 0
        return (not official, not matches_library, -track_count, c.release_id)

    return min(near, key=pref)


def _infer_release_type(track_total: int | None) -> str:
    """Derive RELEASETYPE from track count when MB omits the primary-type."""
    if track_total is None or track_total >= 7:
        return "Album"
    if track_total == 1:
        return "Single"
    return "EP"


def _set(job: Job, **kwargs) -> None:
    """Mutate ``job`` in-place and bump ``updated_at``."""
    for k, v in kwargs.items():
        setattr(job, k, v)
    job.updated_at = now_utc()


def _append_log(job: Job, line: str) -> None:
    """Append a human-readable progress line to the job's log column."""
    job.log = append_job_log(job.log, line.rstrip() + "\n")


def _commit_phase_log(s: Session, job: Job, line: str) -> None:
    """Persist a phase before a potentially slow call and release SQLite's writer."""
    stamp = now_utc()
    _append_log(job, f"{line} [{stamp.strftime('%Y-%m-%d %H:%M:%S UTC')}]")
    job.updated_at = stamp
    s.add(job)
    s.commit()


def is_track_protected(s: Session, path: Path) -> bool:
    """Check the live Track flag for either spelling of a path."""
    paths = {str(path)}
    try:
        paths.add(str(path.resolve()))
    except (OSError, RuntimeError):
        pass
    return s.exec(
        select(Track).where(
            Track.protected.is_(True),
            Track.path.in_(paths),
        )
    ).first() is not None


def _skip_if_protected(s: Session, job: Job, path: Path) -> bool:
    if not is_track_protected(s, path):
        return False
    _set(job, status=JobStatus.skipped)
    _append_log(job, f"Skipped {path.name}: track is protected.")
    s.add(job)
    s.commit()
    log.info("pipeline: skipped protected track %s", path)
    return True


def process(job_id: int) -> None:
    """Top-level worker entry point: load the job, run the pipeline, save errors."""
    with session() as s:
        job = s.get(Job, job_id)
        if not job or job.status not in _PROCESSABLE_STATUSES:
            return
        try:
            _process_inner(s, job)
        except Exception as e:
            # Catch-all: the worker thread must keep running even if one job
            # blows up. The full traceback is preserved on the job row so the
            # UI can surface it.
            log.exception("pipeline failed")
            _set(job, status=JobStatus.error, error=f"{e}\n{traceback.format_exc()}")
            s.add(job)
            s.commit()
            from ..notify import post_error
            post_error(job)


def _process_inner(s: Session, job: Job) -> None:
    src = Path(job.source_path)
    if not src.exists():
        # Requeued jobs have their source moved to the library; fall back to
        # destination_path so the pipeline can re-tag the file in place.
        if job.destination_path and Path(job.destination_path).exists():
            src = Path(job.destination_path)
            job.source_path = str(src)
        else:
            _set(job, status=JobStatus.error, error="Source file not found")
            s.add(job)
            s.commit()
            return

    pinned = (job.candidates_json or {}).get("pinned")
    if not pinned and is_acquisition_input(src):
        _append_log(job, "Skipped: this path is reserved for album completion")
        _set(job, status=JobStatus.skipped)
        s.add(job)
        s.commit()
        return
    if _skip_if_protected(s, job, src):
        return
    _set(job, status=JobStatus.identifying)
    _append_log(job, f"Identifying {src.name}")
    s.add(job)
    s.commit()

    # ----- gather clues from the file itself -----
    existing = existing_tags.read(src)
    fname = filename_parse.parse(src)
    clues = {
        "title": existing.get("title") or fname.get("title"),
        "artist": existing.get("artist") or fname.get("artist"),
        "album": existing.get("album"),
        "duration": existing.get("duration"),
    }
    # Commit (not flush) before the network-bound identify calls below: a
    # flush issues the UPDATE and takes SQLite's write lock, and holding it
    # open across MusicBrainz/AcoustID retries blocks every other writer
    # (watcher enqueues, any POST from the UI) with "database is locked".
    _append_log(job, f"Clues: {clues}")
    s.add(job)
    s.commit()

    if pinned:
        _process_pinned_candidate(s, job, src, existing, pinned)
        return

    # ----- step 0: album-group election -----
    # Files enqueued together from one album folder are identified as a unit:
    # one release is elected for the whole group (ingest/album.py) and every
    # member is assembled from that single release document, so release-level
    # tags cannot scatter across editions. This branch comes BEFORE the MBID
    # short-circuit on purpose — a per-file album id that disagrees with its
    # siblings is exactly the drift that split albums, so inside a group it is
    # demoted to a strongly-weighted election candidate.
    if job.group_key:
        from . import album as album_grouping

        election = None
        _commit_phase_log(s, job, "Electing a MusicBrainz release for this album group")
        try:
            election = album_grouping.get_or_elect(job.group_key)
        except Exception:
            log.exception("album election failed for %s", job.group_key)
        if election is not None:
            if job.id in election.recording_by_job:
                recording_id = election.recording_by_job[job.id]
                recording_doc, track_doc = mbq.recording_on_release(
                    election.release_doc, recording_id
                )
                elected_candidate = mbq.Candidate(
                    score=election.score,
                    recording_id=recording_id,
                    release_id=election.release_id,
                    track=track_doc,
                    raw_recording=recording_doc,
                    raw_release=election.release_doc,
                )
                item = mbq.candidate_payload(elected_candidate, score=election.score)
                item["title"] = item.get("title") or clues.get("title")
                item["artist"] = item.get("artist") or clues.get("artist")
                job.candidates_json = {
                    "items": [item]
                }
                _append_log(
                    job,
                    f"Album group elected release {election.release_id} "
                    f"('{election.release_doc.get('title')}') score={election.score:.3f}",
                )
                if election.score >= settings().score_threshold:
                    _commit_phase_log(
                        s, job, "Fetching album-group recording metadata from MusicBrainz"
                    )
                    try:
                        tags = mbq.assemble_tags(
                            release_id=election.release_id,
                            recording_id=recording_id,
                            rel=election.release_doc,
                        )
                    except Exception as e:
                        _append_log(job, f"group assemble_tags failed: {e}")
                    else:
                        _finalize_and_commit(s, job, src, tags, score=election.score)
                        return
                else:
                    # Whole group goes to review with the elected candidate
                    # first in candidates_json, so one review click can apply
                    # the group's consensus.
                    _append_log(job, "Group score below threshold — review")
                    _set(
                        job,
                        status=JobStatus.needs_review,
                        review_reason=ReviewReason.low_score,
                        score=election.score,
                    )
                    s.add(job)
                    s.commit()
                    return
            else:
                # The rest of the folder matched a release this file isn't on
                # (compilation stray, edition-exclusive bonus track…). Never
                # silently force it onto the album — surface it for review.
                _append_log(
                    job,
                    f"Not on the group's elected release {election.release_id} "
                    f"('{election.release_doc.get('title')}')",
                )
                _set(
                    job,
                    status=JobStatus.needs_review,
                    review_reason=ReviewReason.album_mismatch,
                )
                s.add(job)
                s.commit()
                return
        # No election possible (MB down / zero candidates) — fall through to
        # the per-track path below.
        _append_log(job, "Album group election unavailable — per-track fallback")

    # ----- step 1: short-circuit on existing MBIDs -----
    # If the file was already tagged by Picard (or by us), the MB IDs are the
    # most reliable identifier we can have — skip the search entirely. The
    # finalize step (not a direct _commit_tag_path call) keeps this path under
    # the same dry-run gate and RELEASETYPE/formatting rules as the search
    # path — a dry-run bulk re-tag of an already-tagged library must stay a
    # preview here too.
    if existing.get("mb_track_id") and existing.get("mb_album_id"):
        _commit_phase_log(s, job, "Resolving existing MusicBrainz IDs")
        try:
            tags = mbq.assemble_tags(
                release_id=existing["mb_album_id"],
                recording_id=existing["mb_track_id"],
            )
        except Exception as e:
            # Pre-existing MBIDs occasionally point at deleted/redirected MB
            # entries. Fall through to the regular search path.
            _append_log(job, f"MBID short-circuit failed: {e}")
        else:
            if mbq.matchmaking_tags_allowed(tags, album_hint=clues.get("album")):
                _finalize_and_commit(s, job, src, tags, score=1.0)
                return
            _append_log(job, "Existing MBIDs point to an unwanted compilation; searching again")

    # ----- step 2: MB text search -----
    _commit_phase_log(s, job, "Searching MusicBrainz for candidates")
    cands = mbq.search_candidates(
        title=clues.get("title"),
        artist=clues.get("artist"),
        album=clues.get("album"),
        duration_sec=clues.get("duration"),
        limit=5,
    )

    # ----- step 3: AcoustID fallback when text search came up empty -----
    if (not cands) and settings().acoustid_enabled:
        _commit_phase_log(s, job, "No MusicBrainz matches; searching AcoustID")
        for m in acid.lookup(src)[:3]:
            if not m.recording_id:
                continue
            _commit_phase_log(s, job, "Checking AcoustID match with MusicBrainz")
            try:
                rec = mbq.fetch_recording(m.recording_id)
            except Exception:
                continue
            # AcoustID gives us a recording; we still need a release to
            # form a Candidate. Expand into the first few releases.
            for rel in (rec.get("release-list") or [])[:3]:
                _commit_phase_log(s, job, "Checking MusicBrainz release for AcoustID match")
                try:
                    full_rel = mbq.fetch_release(rel["id"])
                except Exception:
                    continue
                if not mbq.matchmaking_release_allowed(
                    full_rel, album_hints=clues.get("album")
                ):
                    continue
                cands.append(
                    mbq.Candidate(
                        score=m.score,
                        recording_id=m.recording_id,
                        release_id=rel["id"],
                        acoustid_id=m.acoustid_id,
                        raw_recording=rec,
                        raw_release=full_rel,
                    )
                )

    if not cands:
        _set(job, status=JobStatus.needs_review, review_reason=ReviewReason.no_match)
        _append_log(job, "No candidates found")
        s.add(job)
        s.commit()
        return

    # ----- step 4: rank candidates -----
    scored = []
    for c in cands:
        sb = score_candidate(
            candidate_recording=c.raw_recording,
            candidate_release=c.raw_release,
            clues=clues,
            mb_search_score=c.score,
        )
        scored.append((sb.total, sb, c))
    scored.sort(key=lambda x: x[0], reverse=True)

    # Persist the top 5 so the review UI doesn't need to re-query MB.
    job.candidates_json = {
        "items": [mbq.candidate_payload(c, score=t) for (t, _, c) in scored[:5]]
    }
    best_total, _, best = _select_candidate(scored)
    _append_log(job, f"Best candidate score={best_total:.3f}")
    if best is not scored[0][2]:
        _append_log(
            job,
            f"Consensus pick: release {best.release_id} "
            f"('{best.raw_release.get('title')}') over score-leader "
            f"{scored[0][2].release_id} (Δ={scored[0][0] - best_total:.3f})",
        )

    # ----- step 5: branch on threshold -----
    # Gate on the raw score leader: the consensus pick may sit up to
    # _CONSENSUS_EPSILON below it, and preferring a consistent release must
    # not push an otherwise auto-applying job into review.
    threshold = settings().score_threshold
    if scored[0][0] < threshold:
        _set(
            job,
            status=JobStatus.needs_review,
            review_reason=ReviewReason.low_score,
            score=best_total,
        )
        s.add(job)
        s.commit()
        return

    # ----- step 6: fully resolve the chosen candidate -----
    _commit_phase_log(s, job, "Fetching selected MusicBrainz metadata")
    try:
        tags = mbq.assemble_tags(release_id=best.release_id, recording_id=best.recording_id)
        if best.acoustid_id:
            tags.acoustid_id = best.acoustid_id
    except Exception as e:
        _append_log(job, f"assemble_tags failed: {e}")
        _set(
            job,
            status=JobStatus.needs_review,
            review_reason=ReviewReason.no_match,
            score=best_total,
        )
        s.add(job)
        s.commit()
        return

    _finalize_and_commit(s, job, src, tags, score=best_total)


def _process_pinned_candidate(
    s: Session, job: Job, src: Path, existing: dict, pinned: dict
) -> None:
    """Apply only the exact MusicBrainz release slot selected for acquisition."""
    release_id = pinned.get("release_id")
    recording_id = pinned.get("recording_id")
    release_track_id = pinned.get("release_track_id")
    if not all(isinstance(value, str) and value for value in (
        release_id, recording_id, release_track_id
    )):
        raise ValueError("Pinned album candidate is missing MusicBrainz identifiers")

    score = float(pinned.get("score") or 0.0)
    candidate = {
        "recording_id": recording_id,
        "release_id": release_id,
        "score": score,
        "title": pinned.get("title"),
        "artist": pinned.get("artist"),
        "album": pinned.get("album"),
    }
    job.candidates_json = {"items": [candidate], "pinned": pinned}
    _commit_phase_log(s, job, "Fetching pinned MusicBrainz release metadata")
    try:
        tags = mbq.assemble_tags(
            release_id=release_id,
            recording_id=recording_id,
            release_track_id=release_track_id,
        )
    except Exception as exc:
        _append_log(job, f"Pinned MusicBrainz lookup failed: {exc}")
        _set(job, status=JobStatus.needs_review, review_reason=ReviewReason.no_match)
        s.add(job)
        s.commit()
        return

    if (
        tags.mb_album_id != release_id
        or tags.mb_track_id != recording_id
        or tags.mb_releasetrack_id != release_track_id
        or tags.disc != pinned.get("medium_position")
        or tags.track != pinned.get("track_position")
    ):
        _append_log(job, "Pinned MusicBrainz slot no longer matches the release inventory")
        _set(job, status=JobStatus.needs_review, review_reason=ReviewReason.album_mismatch)
        s.add(job)
        s.commit()
        return

    source_ids = (
        ("mb_album_id", release_id),
        ("mb_track_id", recording_id),
        ("mb_release_track_id", release_track_id),
    )
    source_conflicts = [
        name for name, expected in source_ids
        if existing.get(name) and existing[name] != expected
    ]
    for name, expected in (("title", tags.title), ("artist", tags.artist_display), ("album", tags.album)):
        actual = existing.get(name)
        if actual and expected and actual.strip().casefold() != expected.strip().casefold():
            source_conflicts.append(name)
    if source_conflicts:
        _append_log(
            job,
            "Downloaded file metadata conflicts with the pinned release "
            f"({', '.join(source_conflicts)}); routed to Review",
        )
        _set(job, status=JobStatus.needs_review, review_reason=ReviewReason.album_mismatch)
        s.add(job)
        s.commit()
        return

    if score < settings().score_threshold:
        _append_log(job, f"Pinned source confidence {score:.3f} is below the auto-apply threshold")
        _set(job, status=JobStatus.needs_review, review_reason=ReviewReason.low_score, score=score)
        s.add(job)
        s.commit()
        return

    _append_log(
        job,
        f"Applying pinned release slot {pinned.get('medium_position')}-"
        f"{pinned.get('track_position')} ({release_track_id})",
    )
    _finalize_and_commit(s, job, src, tags, score=score)


def prepare_tags(job: Job | None, tags: TrackTags) -> None:
    """Apply the schema guarantees every write path must honor.

    Optional smart formatting, RELEASETYPE inference (the only mandatory
    field) and the RELEASESTATUS default. Shared by ``_finalize_and_commit``
    and the review/apply routes in ``main.py`` — those call
    ``_commit_tag_path`` directly (an explicit user commit must not re-enter
    the dry-run gate), so without this hook their files would skip the
    formatting pass and could be written with no RELEASETYPE at all whenever
    MB lacks a release-group primary-type.
    """
    # ----- optional smart formatting -----
    cfg = settings()
    if cfg.format_title_case or cfg.format_fix_qualifiers or cfg.format_grammar_correct:
        from ..tagging.formatter import apply as _fmt
        kw = dict(
            title_case=cfg.format_title_case,
            fix_quals=cfg.format_fix_qualifiers,
            grammar=cfg.format_grammar_correct,
            grammar_allcaps=cfg.format_grammar_fix_allcaps,
            grammar_contractions=cfg.format_grammar_fix_contractions,
            grammar_possessives=cfg.format_grammar_fix_possessives,
            grammar_punct_spacing=cfg.format_grammar_fix_punct_spacing,
        )
        tags.title = _fmt(tags.title, **kw)
        tags.album = _fmt(tags.album, **kw)
        tags.artist_display = _fmt(tags.artist_display, **kw)
        tags.album_artist_display = _fmt(tags.album_artist_display, **kw)
        tags.composers = [_fmt(c, **kw) or c for c in tags.composers]

    # RELEASETYPE is the only field we treat as mandatory — the user's
    # convention demands one, and getting it wrong (e.g. tagging a single as
    # an album) corrupts a lot of downstream tooling. ``_infer_release_type``
    # always yields a value from the track count, so this never blocks.
    if not tags.release_type:
        # Prefer the release-wide count: track_total is per-disc, and a small
        # final disc must not demote its tracks to "EP" while disc 1 says
        # "Album" — that difference alone splits the album in players.
        # getattr: review/apply paths may pass duck-typed tag objects that
        # predate this field (stubs, stored candidate shims).
        total = getattr(tags, "release_track_total", None) or tags.track_total
        tags.release_type = _infer_release_type(total)
        if job is not None:
            _append_log(job, f"RELEASETYPE inferred as '{tags.release_type}' from track count={total}")

    if not tags.release_status:
        tags.release_status = "Official"


def _finalize_and_commit(s: Session, job: Job, src: Path, tags: TrackTags, *, score: float) -> None:
    """Shared tail of every identification path (MB search, MBID short-circuit).

    Applies the shared schema guarantees (``prepare_tags``) and routes through
    the dry-run gate before anything destructive happens — the gate must sit
    here rather than in the search path only, or a dry-run over an
    already-tagged library (where every file short-circuits on its MBIDs)
    would silently write.
    """
    prepare_tags(job, tags)

    effective_dry_run = (
        job.dry_run_override if job.dry_run_override is not None else settings().dry_run
    )
    if effective_dry_run:
        try:
            lib_root = _job_library_root(s, job)
            dest = build_destination(tags, src.suffix, library_root=lib_root)
        except (DestinationUnresolved, DestinationUnsafe, ValueError) as e:
            _append_log(job, f"Destination unresolved (library scan failed): {e}")
            job.chosen_tags_json = _tags_to_dict(tags)
            _set(
                job,
                score=score,
                status=JobStatus.needs_review,
                review_reason=(ReviewReason.destination_unresolved if isinstance(e, DestinationUnresolved)
                               else ReviewReason.destination_unsafe),
            )
            s.add(job)
            s.commit()
            return
        job.chosen_tags_json = _tags_to_dict(tags)
        _set(
            job,
            destination_path=str(dest),
            score=score,
            status=JobStatus.needs_review,
            review_reason=ReviewReason.dry_run,
        )
        s.add(job)
        s.commit()
        return

    _commit_tag_path(s, job, src, tags, score=score)


def _find_local_cover(src: Path):
    """Cover-art fallback used when the remote CAA fetch fails.

    Gathers the sibling audio files sharing ``src``'s directory (so an album's
    other tracks can donate their embedded art) and hands them, plus the
    directory's sidecar images, to ``coverart.find_local_cover``. Returns a
    ``CoverArt`` or ``None``.
    """
    siblings: list[Path] = []
    try:
        for p in src.parent.iterdir():
            if p == src:
                continue
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                siblings.append(p)
    except OSError:
        pass
    return find_local_cover(src, siblings)


def find_library_duplicate_paths(
    src: Path,
    tags: TrackTags,
    *,
    library_root: Path | None = None,
) -> list[str]:
    """Find likely copies of ``tags`` in the selected destination library.

    The Track index is the library inventory used by the rest of the app. The
    source path is excluded so an in-library re-tag never detects itself.
    """
    from ..models import LibraryFolder, Track

    root = library_root or _pick_library_folder()
    try:
        duration = existing_tags.read(src).get("duration")
    except Exception:
        duration = None
    with session() as lookup:
        folder = lookup.exec(
            select(LibraryFolder).where(LibraryFolder.path == str(root))
        ).first()
        if not folder:
            return []
        tracks = lookup.exec(
            select(Track).where(Track.library_folder_id == folder.id)
        ).all()
    matches = find_duplicate_tracks(
        tracks,
        mb_track_id=tags.mb_track_id,
        artist=tags.artist_display,
        title=tags.title,
        duration=duration,
        exclude_paths=[src],
    )
    return sorted({track.path for track in matches})


def route_duplicate_to_review(
    s: Session, job: Job, tags: TrackTags, duplicate_paths: list[str], *, score: float
) -> None:
    """Persist a no-write duplicate warning with enough data to override it."""
    job.chosen_tags_json = _tags_to_dict(tags)
    candidate_data = dict(job.candidates_json or {})
    items = list(candidate_data.get("items") or [])
    if tags.mb_track_id and tags.mb_album_id and not any(
        item.get("recording_id") == tags.mb_track_id
        and item.get("release_id") == tags.mb_album_id
        for item in items
    ):
        items.insert(0, {
            "recording_id": tags.mb_track_id,
            "release_id": tags.mb_album_id,
            "score": score,
            "title": tags.title,
            "artist": tags.artist_display,
            "album": tags.album,
        })
    candidate_data["items"] = items
    candidate_data["duplicates"] = duplicate_paths
    job.candidates_json = candidate_data
    _append_log(job, "Duplicate detected: " + " | ".join(duplicate_paths))
    _set(
        job,
        status=JobStatus.needs_review,
        review_reason=ReviewReason.duplicate_detected,
        score=score,
    )
    s.add(job)
    s.commit()


def _commit_tag_path(s: Session, job: Job, src: Path, tags: TrackTags, *, score: float) -> None:
    """Final 'happy path' actions: cover art + write + move.

    Also reachable from the review UI's apply handler (after the user picks a
    candidate or overrides RELEASETYPE), so it must be safe to call with a
    pre-assembled ``tags`` object.
    """

    # Fail before fetching/writing anything if templates cannot produce a
    # portable destination. The review record keeps only a bounded diagnostic.
    try:
        if not (job.candidates_json or {}).get("pinned") and is_acquisition_input(src):
            raise DestinationUnsafe("Source is reserved for album completion")
        lib_root = _job_library_root(s, job)
        build_destination(tags, src.suffix, library_root=lib_root)
    except (DestinationUnresolved, DestinationUnsafe, ValueError) as e:
        _append_log(job, f"Unsafe destination: {e}")
        payload = dict(job.candidates_json or {})
        payload["destination_error"] = str(e)[:500]
        job.candidates_json = payload
        _set(
            job, status=JobStatus.needs_review,
            review_reason=(ReviewReason.destination_unresolved if isinstance(e, DestinationUnresolved)
                           else ReviewReason.destination_unsafe),
            score=score,
        )
        s.add(job)
        s.commit()
        return
    if job.review_reason != ReviewReason.duplicate_detected:
        duplicate_paths = find_library_duplicate_paths(src, tags, library_root=lib_root)
        if duplicate_paths:
            route_duplicate_to_review(s, job, tags, duplicate_paths, score=score)
            return

    # ----- cover art (best resolution available) -----
    # Skip the CAA fetch when the caller already supplied cover bytes
    # (e.g. the review UI cover-art picker or a custom upload).
    cover = None
    if not tags.cover_bytes:
        # A CAA *fetch failure* (5xx/SSL/connection) is transient and retriable,
        # so it must not abort the whole job (previously it crashed the pipeline
        # and left the file untagged). Route to review instead — bailing here,
        # before any destructive write/move, keeps ``source_path`` valid so the
        # review "Apply" path can re-run this fetch later. A genuine "no art in
        # CAA" (HTTP 404) returns None and is *not* an error: the job proceeds
        # art-less as before.
        try:
            if tags.mb_album_id:
                _commit_phase_log(s, job, "Fetching cover art from Cover Art Archive")
                cover = fetch_for_release(tags.mb_album_id)
            # The release-group cover is shared across every edition in the group,
            # so it can bleed one album's art onto another. Only use it when the
            # user has explicitly opted in.
            if (
                not cover
                and tags.mb_release_group_id
                and settings().cover_allow_release_group_fallback
            ):
                _commit_phase_log(s, job, "Checking Cover Art Archive release-group fallback")
                cover = fetch_for_release_group(tags.mb_release_group_id)
        except requests.RequestException as e:
            # The remote CAA is unreachable, but a usable cover may be sitting
            # right next to the file (a sidecar image, or art already embedded
            # in this track or a sibling album track). Try that before parking
            # the job in review — an outage otherwise clogs the queue with
            # retriable items even when the art is available locally.
            local = _find_local_cover(src)
            if local is not None:
                cover = local
                _append_log(
                    job,
                    f"Cover art fetch failed ({e}); used local cover "
                    f"{cover.width}x{cover.height} ({cover.mime})",
                )
            else:
                _append_log(job, f"Cover art fetch failed ({e}); routing to review")
                _set(
                    job,
                    status=JobStatus.needs_review,
                    review_reason=ReviewReason.cover_fetch_failed,
                    score=score,
                )
                s.add(job)
                s.commit()
                return
        if cover:
            tags.cover_bytes = cover.data
            tags.cover_mime = cover.mime
            _append_log(job, f"Fetched cover {cover.width}x{cover.height} ({cover.mime})")

    # ----- lyrics + advisory -----
    from ..tagging.partial import read_lyrics_bundle

    previous_info: dict = {}
    previous_lyrics = previous_ttml = None
    try:
        # Read under the same per-path lock used by the final rewrite. The
        # network request happens after releasing it; the final locked read
        # below closes the race with another in-process lyric edit.
        with filelock.path_lock(src):
            previous_info = existing_tags.read(src)
            previous_lyrics, previous_ttml = read_lyrics_bundle(src)
    except Exception as exc:
        log.debug("could not read existing lyrics from %s: %s", src, exc)
    had_lyrics = _has_embedded_lyrics(previous_info, previous_lyrics, previous_ttml)
    lyrics_replaced = False
    advisory_replaced = False
    if _should_fetch_lyrics(
        enabled=settings().lyrics_enabled,
        skip_existing=settings().lyrics_skip_existing,
        has_existing=had_lyrics,
    ):
        from ..tagging import lyrics_fetcher
        from ..tagging.advisory import is_explicit

        _commit_phase_log(s, job, "Fetching lyrics from configured providers")
        fetched = lyrics_fetcher.fetch_result(
            artist=tags.artist_display,
            title=tags.title,
            album=tags.album,
            duration=previous_info.get("duration"),
        )
        if fetched is not None:
            tags.lyrics = fetched.text
            tags.lyrics_ttml = fetched.ttml
            lyrics_replaced = True
            # Only auto-fill advisory when the caller hasn't set one — a manual
            # "explicit"/"clean" choice on the review card must survive.
            if tags.advisory is None:
                tags.advisory = 1 if is_explicit(fetched.text) else 0
                advisory_replaced = True
            rating = "explicit" if tags.advisory else "clean"
            _append_log(
                job,
                f"Lyrics fetched from {fetched.provider} "
                f"({fetched.sync_level}; {rating})",
            )
        else:
            _append_log(job, "No lyrics found")
    elif settings().lyrics_enabled and had_lyrics:
        _append_log(job, "Lyrics fetch skipped (already embedded)")

    _set(job, status=JobStatus.tagging, score=score)
    job.chosen_tags_json = _tags_to_dict(tags)
    s.add(job)
    s.commit()

    # ----- snapshot original tags before the destructive write (for revert) -----
    # Held for the full write+move so a concurrent revert/move-back (HTTP
    # thread) can't read/rewrite the same file mid-flight (S2).
    with filelock.path_lock(src):
        if _skip_if_protected(s, job, src):
            return
        try:
            current_info = existing_tags.read(src)
            current_lyrics, current_ttml = read_lyrics_bundle(src)
            lyrics_replaced = _preserve_embedded_lyrics(
                tags,
                current_info,
                current_lyrics,
                current_ttml,
                skip_existing=settings().lyrics_skip_existing,
                lyrics_replaced=lyrics_replaced,
                advisory_replaced=advisory_replaced,
            )
        except Exception as exc:
            log.debug("could not preserve existing lyrics on %s: %s", src, exc)
            # If the final read fails after a successful initial read, retain
            # that known bundle rather than letting the canonical writer clear
            # lyrics (and advisory) that it could no longer inspect.
            _preserve_embedded_lyrics(
                tags,
                previous_info,
                previous_lyrics,
                previous_ttml,
                skip_existing=settings().lyrics_skip_existing,
                lyrics_replaced=lyrics_replaced,
                advisory_replaced=advisory_replaced,
            )
        job.chosen_tags_json = _tags_to_dict(tags)
        s.add(job)
        original_snapshot = snapshot.capture(src)
        if original_snapshot is None:
            message = "Could not snapshot original tags; refusing to rewrite file."
            _append_log(job, message)
            _set(job, status=JobStatus.error, error=message)
            s.add(job)
            s.commit()
            return
        original_path = str(src)

        # ----- write tags -----
        try:
            write_tags(src, tags)
        except Exception as e:
            _append_log(job, f"write_tags failed: {e}")
            _set(job, status=JobStatus.error, error=str(e))
            s.add(job)
            s.commit()
            return

        # ----- move into library -----
        try:
            dest = build_destination(tags, src.suffix, library_root=lib_root, ensure_dirs=True)
        except (DestinationUnresolved, DestinationUnsafe, ValueError) as e:
            # Moving anyway could mint a case-variant twin directory (the
            # library-nuking failure mode on network shares) — leave the file
            # where it is and let the user retry from review. The in-place tag
            # write above is just as destructive as the happy path's, so it
            # must stay auditable/revertible.
            _append_log(job, f"Destination unresolved (library scan failed): {e}")
            _record_change(
                s,
                job,
                original_path=original_path,
                original_snapshot=original_snapshot,
                dest=src,
                new_tags=job.chosen_tags_json,
                cover_jpg_created=False,
            )
            _set(
                job,
                status=JobStatus.needs_review,
                review_reason=(
                    ReviewReason.destination_unresolved
                    if isinstance(e, DestinationUnresolved)
                    else ReviewReason.destination_unsafe
                ),
            )
            s.add(job)
            s.commit()
            return
        # Persist the destination *before* the physical move. If the worker is hard
        # killed (OOM/SIGKILL) mid-move, the job row already records where the file
        # is headed, so crash recovery in ``_process_inner`` (which falls back to
        # ``destination_path`` when the source is gone) can find the moved file and
        # re-tag it in place instead of erroring "Source file not found" and leaving
        # an orphaned, unindexed file in the library.
        _set(job, status=JobStatus.moving, destination_path=str(dest))
        s.add(job)
        s.commit()

        result = move(src, dest, overwrite=False)
        if not result.moved and result.conflict:
            # Don't auto-overwrite — kick to review so the user decides.
            _append_log(job, f"Destination conflict: {dest}")
            # The tags were already rewritten in place above — that write is
            # just as destructive as the happy path's, so it must be auditable
            # and revertible even though the move was blocked. file_path is
            # ``src`` (where the file actually still lives); resolve_conflict
            # re-points the row when the user later moves the file.
            _record_change(
                s,
                job,
                original_path=original_path,
                original_snapshot=original_snapshot,
                dest=src,
                new_tags=job.chosen_tags_json,
                cover_jpg_created=False,
            )
            _set(
                job,
                status=JobStatus.needs_review,
                review_reason=ReviewReason.destination_conflict,
                destination_path=str(dest),
            )
            s.add(job)
            s.commit()
            return

        move_lyric_sidecar(src, dest)

        # ----- side-effect: write cover.jpg next to the file -----
        cover_jpg = dest.parent / "cover.jpg"
        cover_jpg_created = False
        if not is_track_protected(s, src):
            with filelock.path_lock(cover_jpg):
                cover_existed = cover_jpg.exists()
                if cover:
                    write_cover_jpg(
                        dest.parent,
                        cover.data,
                        min_overwrite_pixels=settings().cover_min_overwrite_pixels,
                        new_width=cover.width,
                    )
                elif tags.cover_bytes:
                    # User-supplied art (picker or custom upload): always write sidecar.
                    write_cover_jpg(
                        dest.parent,
                        tags.cover_bytes,
                        min_overwrite_pixels=0,
                        new_width=0,
                    )
                cover_jpg_created = not cover_existed and cover_jpg.exists()
        track = _upsert_track(s, dest, tags, lib_root, original_path=original_path)
        job.track_id = track.id
        _set(job, destination_path=str(dest))
        _append_log(job, f"Done -> {dest}")
        # Resolve server-side review drafts while retaining external outcomes.
        from ..review_state import cleanup_review_state
        cleanup_review_state(s, job.id)
        s.add(job)

        # Keep the job active until every final DB write is complete: restore's
        # idle check relies on active job rows to avoid swapping the DB beneath
        # a worker's open session.
        _record_change(
            s,
            job,
            original_path=original_path,
            original_snapshot=original_snapshot,
            dest=dest,
            new_tags=job.chosen_tags_json,
            cover_jpg_created=cover_jpg_created,
        )
        _set(job, status=JobStatus.done)
        s.add(job)
        s.commit()

    from ..notify import post_done
    post_done(job, tags)


def _record_change(
    s: Session,
    job: Job,
    *,
    original_path: str,
    original_snapshot: dict,
    dest: Path,
    new_tags: dict,
    cover_jpg_created: bool,
) -> None:
    """Persist a durable FileChange audit row."""
    change = FileChange(
        job_id=job.id,
        file_path=str(dest),
        original_path=original_path,
        original_name=job.original_name,
        original_tags_json=original_snapshot or {},
        new_tags_json=new_tags or {},
        cover_jpg_created=cover_jpg_created,
    )
    s.add(change)
    s.commit()

    # Audit records are not ordinary housekeeping data. Retention is an
    # explicit future product feature, never an implicit ingest side effect.


def _job_library_root(s: Session, job: Job) -> Path:
    from ..models import LibraryFolder

    folder_id = ((job.candidates_json or {}).get("pinned") or {}).get("library_folder_id")
    if folder_id is None:
        return _pick_library_folder()
    folder = s.get(LibraryFolder, folder_id)
    if not folder or not folder.enabled or not Path(folder.path).is_dir():
        raise DestinationUnresolved("The selected album library is unavailable or disabled")
    return Path(folder.path)


def _pick_library_folder() -> Path:
    """Return the path of the first enabled LibraryFolder (by priority, then id).

    Falls back to env().library_path if the table is somehow empty — this
    should not happen after the DB seed in db.py, but guards against it.
    """
    from ..models import LibraryFolder
    with session() as s:
        folder = s.exec(
            select(LibraryFolder)
            .where(LibraryFolder.enabled == True)  # noqa: E712
            .order_by(LibraryFolder.priority, LibraryFolder.id)
        ).first()
    return Path(folder.path) if folder else env().library_path


def _upsert_track(
    s: Session, dest: Path, tags: TrackTags, lib_root: Path, original_path: str | None = None
) -> "Track":
    """Create or update the Track row for a successfully moved file.

    ``original_path`` is the file's pre-move location. When a re-tagged
    in-library file moves to a new canonical destination, the row indexed at
    the old path must be re-pointed rather than left behind — otherwise the
    library lists a phantom entry (and double-counts) until the next scan's
    prune, and the old row's ``protected`` flag is lost to a fresh insert.
    """
    from ..models import LibraryFolder, Track

    folder_row = s.exec(
        select(LibraryFolder).where(LibraryFolder.path == str(lib_root))
    ).first()
    folder_id = folder_row.id if folder_row else None

    now = now_utc()
    duration = existing_tags.read(dest).get("duration")
    existing = s.exec(select(Track).where(Track.path == str(dest))).first()
    if existing is None and original_path and original_path != str(dest):
        existing = s.exec(select(Track).where(Track.path == original_path)).first()
        if existing:
            existing.path = str(dest)
    if existing:
        existing.library_folder_id = folder_id
        existing.title = tags.title
        existing.artist = tags.artist_display
        existing.album = tags.album
        existing.album_artist = tags.album_artist_display
        existing.track_num = tags.track
        existing.track_total = tags.track_total
        existing.disc_num = tags.disc
        existing.disc_total = tags.disc_total
        existing.mb_track_id = tags.mb_track_id
        existing.mb_album_id = tags.mb_album_id
        existing.mb_release_track_id = tags.mb_releasetrack_id
        existing.mb_release_group_id = tags.mb_release_group_id
        existing.mb_album_artist_id = (
            tags.mb_album_artist_ids[0] if tags.mb_album_artist_ids else None
        )
        existing.advisory = tags.advisory
        existing.has_lyrics = bool(tags.lyrics or tags.lyrics_ttml)
        existing.duration = duration
        existing.last_seen = now
        s.add(existing)
        s.commit()
        s.refresh(existing)
        return existing

    track = Track(
        path=str(dest),
        library_folder_id=folder_id,
        title=tags.title,
        artist=tags.artist_display,
        album=tags.album,
        album_artist=tags.album_artist_display,
        track_num=tags.track,
        track_total=tags.track_total,
        disc_num=tags.disc,
        disc_total=tags.disc_total,
        mb_track_id=tags.mb_track_id,
        mb_album_id=tags.mb_album_id,
        mb_release_track_id=tags.mb_releasetrack_id,
        mb_release_group_id=tags.mb_release_group_id,
        mb_album_artist_id=(
            tags.mb_album_artist_ids[0] if tags.mb_album_artist_ids else None
        ),
        advisory=tags.advisory,
        has_lyrics=bool(tags.lyrics or tags.lyrics_ttml),
        duration=duration,
        indexed_at=now,
        last_seen=now,
    )
    s.add(track)
    s.commit()
    s.refresh(track)
    return track


def _tags_to_dict(tags) -> dict:
    """JSON-safe view of a ``TrackTags`` for storage on the job row.

    We drop ``cover_bytes`` because it's a binary blob (and large) — the
    cover is embedded in the file, not stored in the DB.
    """
    return {k: v for k, v in tags.__dict__.items() if k != "cover_bytes"}


def _has_embedded_lyrics(info: dict, lyrics: str | None, ttml: str | None) -> bool:
    return bool(info.get("has_lyrics") or lyrics or ttml)


def _should_fetch_lyrics(*, enabled: bool, skip_existing: bool, has_existing: bool) -> bool:
    return enabled and not (skip_existing and has_existing)


def _preserve_embedded_lyrics(
    tags: TrackTags,
    info: dict,
    lyrics: str | None,
    ttml: str | None,
    *,
    skip_existing: bool,
    lyrics_replaced: bool,
    advisory_replaced: bool = False,
) -> bool:
    """Carry lyrics/advisory across the writers' canonical tag-set replacement."""
    if skip_existing and _has_embedded_lyrics(info, lyrics, ttml):
        # Skip-if-embedded wins even if a concurrent edit completed after the
        # earlier read and while the lyrics lookup was in flight.
        tags.lyrics = lyrics
        tags.lyrics_ttml = ttml
        if tags.advisory is None or advisory_replaced:
            tags.advisory = info.get("advisory")
        return False
    if not lyrics_replaced:
        # A disabled fetch or upstream miss must never turn the canonical
        # clear-and-rewrite into accidental lyric deletion.
        if tags.lyrics is None:
            tags.lyrics = lyrics
        if tags.lyrics_ttml is None:
            tags.lyrics_ttml = ttml
        if tags.advisory is None:
            tags.advisory = info.get("advisory")
    return lyrics_replaced


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

_worker_thread: threading.Thread | None = None
_worker_lock = threading.Lock()
_worker_stop = threading.Event()
_worker_wake = threading.Event()


def _next_queued_job_id() -> int | None:
    with session() as s:
        return s.exec(
            select(Job.id)
            .where(Job.kind == "ingest", Job.status == JobStatus.queued)
            .order_by(Job.id)
            .limit(1)
        ).first()


def _worker_loop(stop: threading.Event, wake: threading.Event) -> None:
    """Poll durable ingest rows and process them serially.

    Single-threaded by design: MB rate-limits to 1 req/sec, so parallelism
    wouldn't help, and serialization keeps the SQLite write traffic simple.
    """
    while not stop.is_set():
        wake.clear()
        try:
            job_id = _next_queued_job_id()
        except Exception:
            log.exception("worker could not read queued jobs")
            stop.wait(0.25)
            continue
        if stop.is_set():
            return
        if job_id is None:
            wake.wait(5)
            continue
        try:
            process(job_id)
        except Exception:
            log.exception("worker error")
            stop.wait(0.25)


def start_worker() -> None:
    """Idempotently start the worker thread. Called from FastAPI's startup hook."""
    global _worker_thread, _worker_stop, _worker_wake
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _worker_stop = threading.Event()
        _worker_wake = threading.Event()
        _worker_thread = threading.Thread(
            target=_worker_loop,
            args=(_worker_stop, _worker_wake),
            name="dragontag-pipeline",
            daemon=True,
        )
        _worker_thread.start()


def submit(_job_id: int) -> None:
    """Wake the durable DB feeder after a job row has been committed."""
    start_worker()
    _worker_wake.set()


def stop_worker() -> None:
    """Stop after the active item; queued database rows survive for recovery."""
    global _worker_thread
    with _worker_lock:
        thread = _worker_thread
        stop, wake = _worker_stop, _worker_wake
        if thread is None:
            return
        stop.set()
        wake.set()
    thread.join(timeout=10)
    if thread.is_alive():
        log.error("pipeline worker did not stop before shutdown")
        return
    with _worker_lock:
        if _worker_thread is thread:
            _worker_thread = None


def resubmit_pending() -> None:
    """Re-queue jobs that were mid-flight at last shutdown.

    Anything in queued/identifying/tagging/moving is safe to restart from
    scratch because the pipeline is idempotent until the move step (the
    final move is the only destructive operation, and ``needs_review`` /
    ``done`` jobs are skipped). The DB feeder starts only after this pass.
    """
    from ..models import ACTIVE_JOB_STATUSES
    with session() as s:
        rows = s.exec(
            select(Job).where(Job.status.in_(list(ACTIVE_JOB_STATUSES)))
        ).all()
        # Non-ingest tasks (scans, organizes, …) don't carry enough state to
        # resume — mark them failed instead of feeding them to the pipeline.
        for j in rows:
            if j.manual_selection:
                if j.status in (JobStatus.tagging, JobStatus.moving):
                    j.status = JobStatus.needs_review
                    j.error = "manual selection interrupted by restart; review before retrying"
                else:
                    j.status = JobStatus.skipped
                    j.error = "manual selection not resumed after restart"
                s.add(j)
            elif j.kind != "ingest" or j.status == JobStatus.running:
                j.status = JobStatus.error
                j.error = "interrupted by restart"
                s.add(j)
            elif j.status != JobStatus.queued:
                j.status = JobStatus.queued
                s.add(j)
        s.commit()
