from __future__ import annotations

import re
from types import SimpleNamespace
from uuid import uuid4

from sqlmodel import select

from dragontag.app.db import session
from dragontag.app.ingest import pipeline
from dragontag.app.models import Job, JobStatus, ReviewReason
from dragontag.app.tagging.schema import TrackTags


def test_musicbrainz_phase_is_committed_before_network_search(tmp_path, monkeypatch):
    source = tmp_path / "song.flac"
    source.write_bytes(b"audio")
    job = pipeline.enqueue(source, dry_run=True)
    monkeypatch.setattr(
        pipeline,
        "settings",
        lambda: SimpleNamespace(acoustid_enabled=False),
    )
    monkeypatch.setattr(
        pipeline.existing_tags,
        "read",
        lambda _path: {"title": "Song", "artist": "Artist"},
    )
    probes = []

    def search(**_kwargs):
        with session() as s:
            row = s.get(Job, job.id)
            assert re.search(
                r"Searching MusicBrainz for candidates "
                r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC\]",
                row.log,
            )
            probe_path = f"phase-probe-{uuid4().hex}"
            probe = Job(
                source_path=probe_path,
                original_name="probe",
                status=JobStatus.done,
            )
            s.add(probe)
            s.commit()
            probes.append(probe_path)
        return []

    monkeypatch.setattr(pipeline.mbq, "search_candidates", search)

    pipeline.process(job.id)

    with session() as s:
        row = s.get(Job, job.id)
        assert row.status == JobStatus.needs_review
        assert row.review_reason == ReviewReason.no_match
        assert "Searching MusicBrainz for candidates" in row.log
        for probe in s.exec(select(Job).where(Job.source_path.in_(probes))).all():
            s.delete(probe)
        s.delete(row)
        s.commit()


def test_acoustid_and_musicbrainz_expansion_phases_commit_before_calls(
    tmp_path, monkeypatch,
):
    source = tmp_path / "fingerprint.flac"
    source.write_bytes(b"audio")
    job = pipeline.enqueue(source, dry_run=True)
    monkeypatch.setattr(
        pipeline,
        "settings",
        lambda: SimpleNamespace(acoustid_enabled=True),
    )
    monkeypatch.setattr(
        pipeline.existing_tags,
        "read",
        lambda _path: {"title": "Song", "artist": "Artist"},
    )
    monkeypatch.setattr(pipeline.mbq, "search_candidates", lambda **_kwargs: [])
    match = SimpleNamespace(recording_id="recording-id", score=0.9, acoustid_id="acid-id")
    probes = []

    def assert_phase_committed(message):
        with session() as s:
            row = s.get(Job, job.id)
            assert re.search(
                re.escape(message) + r" \[\d{4}-\d{2}-\d{2} "
                r"\d{2}:\d{2}:\d{2} UTC\]",
                row.log,
            )
            probe_path = f"acoustid-probe-{uuid4().hex}"
            s.add(Job(
                source_path=probe_path,
                original_name="probe",
                status=JobStatus.done,
            ))
            s.commit()
            probes.append(probe_path)

    def acoustid_lookup(_path):
        assert_phase_committed("No MusicBrainz matches; searching AcoustID")
        return [match]

    def fetch_recording(_recording_id):
        assert_phase_committed("Checking AcoustID match with MusicBrainz")
        return {"release-list": [{"id": "release-id"}]}

    def fetch_release(_release_id):
        assert_phase_committed("Checking MusicBrainz release for AcoustID match")
        return {}

    monkeypatch.setattr(pipeline.acid, "lookup", acoustid_lookup)
    monkeypatch.setattr(pipeline.mbq, "fetch_recording", fetch_recording)
    monkeypatch.setattr(pipeline.mbq, "fetch_release", fetch_release)
    monkeypatch.setattr(pipeline.mbq, "matchmaking_release_allowed", lambda *_a, **_k: False)

    pipeline.process(job.id)

    with session() as s:
        row = s.get(Job, job.id)
        assert row.status == JobStatus.needs_review
        assert "No MusicBrainz matches; searching AcoustID" in row.log
        assert "Checking AcoustID match with MusicBrainz" in row.log
        assert "Checking MusicBrainz release for AcoustID match" in row.log
        s.delete(row)
        for probe in s.exec(select(Job).where(Job.source_path.in_(probes))).all():
            s.delete(probe)
        s.commit()


def test_cover_and_lyrics_phases_are_committed_without_logging_lyrics(
    tmp_path, monkeypatch,
):
    from dragontag.app.config import UserSettings
    from dragontag.app.tagging import partial, lyrics_fetcher

    source = tmp_path / "song.wav"
    source.write_bytes(b"audio")
    token = uuid4().hex
    with session() as s:
        job = Job(
            source_path=str(source),
            original_name=source.name,
            status=JobStatus.tagging,
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id

    monkeypatch.setattr(
        pipeline,
        "settings",
        lambda: UserSettings(
            lyrics_enabled=True,
            lyrics_skip_existing=False,
            cover_allow_release_group_fallback=False,
        ),
    )
    monkeypatch.setattr(pipeline, "find_library_duplicate_paths", lambda *_a, **_k: [])
    monkeypatch.setattr(pipeline.existing_tags, "read", lambda _path: {})
    monkeypatch.setattr(partial, "read_lyrics_bundle", lambda _path: (None, None))
    monkeypatch.setattr(pipeline.snapshot, "capture", lambda _path: {})
    monkeypatch.setattr(
        pipeline,
        "write_tags",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("stop after phases")),
    )

    probes: list[str] = []

    def observe_committed_phase(message):
        with session() as s:
            row = s.get(Job, job_id)
            assert re.search(
                re.escape(message) + r" \[\d{4}-\d{2}-\d{2} "
                r"\d{2}:\d{2}:\d{2} UTC\]",
                row.log,
            )
            probe_path = f"phase-probe-{token}-{len(probes)}"
            s.add(Job(
                source_path=probe_path,
                original_name="probe",
                status=JobStatus.done,
            ))
            s.commit()
            probes.append(probe_path)

    monkeypatch.setattr(
        pipeline,
        "fetch_for_release",
        lambda _release_id: (
            observe_committed_phase("Fetching cover art from Cover Art Archive")
            or None
        ),
    )

    def fetch_lyrics(**_kwargs):
        observe_committed_phase("Fetching lyrics from configured providers")
        return SimpleNamespace(
            text="PRIVATE_LYRIC_PAYLOAD",
            ttml=None,
            provider="mock",
            sync_level="plain",
        )

    monkeypatch.setattr(lyrics_fetcher, "fetch_result", fetch_lyrics)

    with session() as s:
        job = s.get(Job, job_id)
        pipeline._commit_tag_path(
            s,
            job,
            source,
            TrackTags(
                title="Song",
                artist_display="Artist",
                album="Album",
                mb_album_id="release-id",
            ),
            score=1.0,
        )

    with session() as s:
        row = s.get(Job, job_id)
        assert row.status == JobStatus.error
        assert "Fetching cover art from Cover Art Archive" in row.log
        assert "Fetching lyrics from configured providers" in row.log
        assert "PRIVATE_LYRIC_PAYLOAD" not in row.log
        s.delete(row)
        for probe in s.exec(select(Job).where(Job.source_path.in_(probes))).all():
            s.delete(probe)
        s.commit()
