"""A failed original-tag snapshot must stop either destructive write path."""
from types import SimpleNamespace

from dragontag.app.db import session
from dragontag.app.ingest import pipeline
from dragontag.app.models import Job, JobStatus, Track
from dragontag.app.tagging.schema import TrackTags


def test_ingest_does_not_write_when_snapshot_fails(tmp_path, monkeypatch):
    from dragontag.app.tagging import partial

    src = tmp_path / "song.wav"
    src.write_bytes(b"audio")
    before = src.read_bytes()
    with session() as s:
        job = Job(source_path=str(src), original_name=src.name, status=JobStatus.tagging)
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id

    monkeypatch.setattr(
        pipeline,
        "settings",
        lambda: SimpleNamespace(lyrics_enabled=False, lyrics_skip_existing=True),
    )
    monkeypatch.setattr(pipeline, "_job_library_root", lambda *_args: tmp_path / "library")
    monkeypatch.setattr(pipeline, "build_destination", lambda *_args, **_kwargs: tmp_path / "dest.wav")
    monkeypatch.setattr(pipeline, "find_library_duplicate_paths", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(pipeline.existing_tags, "read", lambda _path: {})
    monkeypatch.setattr(partial, "read_lyrics_bundle", lambda _path: (None, None))
    monkeypatch.setattr(pipeline.snapshot, "capture", lambda _path: None)
    writes = []
    monkeypatch.setattr(pipeline, "write_tags", lambda *args: writes.append(args))

    with session() as s:
        pipeline._commit_tag_path(
            s, s.get(Job, job_id), src, TrackTags(title="Replacement", cover_bytes=b"art"),
            score=1.0,
        )

    assert writes == []
    assert src.read_bytes() == before
    with session() as s:
        job = s.get(Job, job_id)
        assert job.status == JobStatus.error
        assert "snapshot" in job.error.lower()


def test_library_retag_does_not_write_when_snapshot_fails(tmp_path, monkeypatch):
    from dragontag.app.identify import musicbrainz as mbq
    from dragontag.app.library import retag
    from dragontag.app.tagging import coverart, snapshot, writers

    path = tmp_path / "song.wav"
    path.write_bytes(b"audio")
    before = path.read_bytes()
    with session() as s:
        track = Track(path=str(path), title="Existing", artist="Artist")
        s.add(track)
        s.commit()
        s.refresh(track)
        track_id = track.id

    monkeypatch.setattr(
        mbq,
        "assemble_tags",
        lambda **_kwargs: TrackTags(title="Replacement", mb_album_id="release"),
    )
    monkeypatch.setattr(coverart, "fetch_for_release", lambda _release_id: None)
    monkeypatch.setattr(snapshot, "capture", lambda _path: None)
    writes = []
    monkeypatch.setattr(writers, "write_tags", lambda *args: writes.append(args))

    ok, message = retag.apply_match(track_id, "recording", "release")

    assert not ok
    assert "snapshot" in message.lower()
    assert writes == []
    assert path.read_bytes() == before
