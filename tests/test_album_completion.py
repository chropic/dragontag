import wave
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import select

import dragontag.app.album_completion as completion
from dragontag.app.album_completion import (
    _audio_quality,
    _existing_stage,
    _stage_copy,
    _transfer_outcome,
    choose_source,
)
from dragontag.app.slskd import SlskdClient
from dragontag.app.tasks import TaskCancelled, TaskCtx


def _slot(**changes):
    return {
        "medium_position": 1,
        "track_position": 2,
        "title": "A Song",
        "album": "The Album",
        "duration_ms": 5000,
        "credited_artists": ["The Artist"],
        **changes,
    }


def _response(username="peer"):
    return {
        "username": username,
        "files": [{
            "filename": "Music/The Album/The Artist - A Song.flac",
            "size": 4096,
            "length": 5,
            "bitRate": 800,
        }],
    }


class _ActivityCtx:
    def __init__(self):
        self.phases = []
        self.progress_rows = []

    def phase(self, message, *, item=None):
        self.phases.append((message, item))

    def progress(self, *args, **kwargs):
        self.progress_rows.append((args, kwargs))

    def check_cancelled(self):
        pass


def test_album_completion_stays_disabled_until_all_configuration_is_ready(
    tmp_path, monkeypatch
):
    cfg = type("Cfg", (), {
        "album_completion_enabled": True,
        "slskd_url": "http://slskd:5030",
        "resolve_slskd_api_key": lambda self: "secret",
        "slskd_downloads_path": tmp_path / "downloads",
        "staging_path": tmp_path / "staging",
    })()
    monkeypatch.setattr(completion, "env", lambda: cfg)

    assert not completion.configured()
    cfg.slskd_downloads_path.mkdir()
    cfg.staging_path.mkdir()
    assert completion.configured()
    cfg.slskd_url = "https://user:password@slskd:5030"
    assert not completion.configured()


def test_choose_source_requires_one_exact_qualified_file():
    assert choose_source([_response()], _slot())["username"] == "peer"
    assert choose_source([_response(), _response("other")], _slot()) is None

    low_quality = _response()
    low_quality["files"][0].update(filename="The Artist - A Song.mp3", bitRate=192)
    assert choose_source([low_quality], _slot()) is None

    wrong_duration = _response()
    wrong_duration["files"][0]["length"] = 30
    assert choose_source([wrong_duration], _slot()) is None

    wrong_album = _response()
    wrong_album["files"][0]["filename"] = "Music/Other Album/The Artist - A Song.flac"
    assert choose_source([wrong_album], _slot()) is None

    live_version = _response()
    live_version["files"][0]["filename"] = "Music/The Album/The Artist - A Song (Live).flac"
    assert choose_source([live_version], _slot()) is None


def test_stage_copy_leaves_slskd_download_untouched_and_is_reusable(tmp_path):
    source = tmp_path / "completed.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x00\x00" * 8000 * 5)
    original = source.read_bytes()
    staging = tmp_path / "staging"
    staging.mkdir()
    release_id, batch_id = str(uuid4()), str(uuid4())

    staged = _stage_copy(
        source, staging, release_id, _slot(), batch_id, 5, len(original)
    )

    assert staged.read_bytes() == original
    assert source.read_bytes() == original
    assert _audio_quality(staged, 5) == (True, "")
    assert _existing_stage(
        staging, release_id, _slot(), 5, batch_id, {"extension": ".wav", "size": len(original)},
    ) == staged
    with pytest.raises(FileExistsError):
        _stage_copy(source, staging, release_id, _slot(), batch_id, 5, len(original))


def test_cancelled_stage_copy_leaves_source_and_published_staging_untouched(tmp_path):
    source = tmp_path / "completed.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x00\x00" * 8000 * 5)
    original = source.read_bytes()
    staging = tmp_path / "staging"
    staging.mkdir()

    class Cancel:
        def check_cancelled(self):
            raise TaskCancelled()

    with pytest.raises(TaskCancelled):
        _stage_copy(
            source, staging, str(uuid4()), _slot(), str(uuid4()), 5,
            len(original), Cancel(),
        )

    assert source.read_bytes() == original
    assert list(staging.rglob("*.wav")) == []


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (48, "success"),
        (16, "failed"),
        (80, "failed"),
        (144, "failed"),
        (272, "failed"),
        (528, "failed"),
        (1040, "failed"),
        ("Completed, Succeeded", "success"),
        ("Completed", "failed"),
        ("Completed, Errored", "failed"),
        ("InProgress", "pending"),
    ],
)
def test_slskd_transfer_state_requires_a_terminal_outcome(state, expected):
    assert _transfer_outcome({"state": state}) == expected


def test_waiting_for_slskd_logs_a_safe_transfer_phase(tmp_path, monkeypatch):
    completed = tmp_path / "download.flac"
    completed.write_bytes(b"audio")
    source = {
        "username": "peer",
        "filename": "private/share/never-log-this.flac",
        "size": 5,
    }
    client = SimpleNamespace(get_batch=lambda _batch_id: {
        "transfers": [{
            **source,
            "state": "Completed, Succeeded",
        }],
    })
    monkeypatch.setattr(
        completion,
        "_single_completed_file",
        lambda *_args: completed,
    )
    ctx = _ActivityCtx()

    result = completion._wait_batch(
        client, "batch", source, tmp_path, "destination", ctx, 0, "Track 1",
    )

    assert result == completed
    assert ctx.phases == [("Waiting for slskd transfer", "Track 1")]
    assert "never-log-this" not in repr((ctx.phases, ctx.progress_rows))


class _Response:
    def __init__(self, payload=None, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(response=self)

    def json(self):
        return self.payload


class _Http:
    def __init__(self, responses):
        self.headers = {}
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def test_slskd_adapter_uses_pinned_v0_search_and_batch_contract():
    search_id, batch_id = str(uuid4()), str(uuid4())
    http = _Http([
        _Response({"id": search_id}),
        _Response({"batch": {"id": batch_id}, "failures": []}, status_code=201),
    ])
    client = SlskdClient("http://slskd:5030/", "secret", http=http)

    assert client.start_search("The Artist A Song") == search_id
    result = client.enqueue_download(
        username="peer",
        filename="Music/The Artist - A Song.flac",
        size=4096,
        search_id=search_id,
        batch_id=batch_id,
        destination=f"dragontag-album-completion/{batch_id}",
    )

    assert result["failures"] == []
    assert http.calls[0][1] == "http://slskd:5030/api/v0/searches"
    assert http.calls[0][2]["json"]["searchTimeout"] == 8000
    assert http.calls[1][1] == "http://slskd:5030/api/v0/transfers/downloads/batches"
    assert http.calls[1][2]["json"]["options"]["destination"].startswith(
        "dragontag-album-completion/"
    )
    assert client.http.headers["X-API-Key"] == "secret"


def test_slskd_search_cancellation_stops_remote_search():
    search_id = str(uuid4())
    http = _Http([_Response(status_code=200)])
    client = SlskdClient("http://slskd:5030", "secret", http=http)

    def cancelled(_self):
        raise TaskCancelled()

    with pytest.raises(TaskCancelled):
        client.search_responses(search_id, type("Ctx", (), {"check_cancelled": cancelled})())

    assert http.calls == [(
        "PUT",
        f"http://slskd:5030/api/v0/searches/{search_id}",
        {"timeout": 15.0, "allow_redirects": False},
    )]


def test_completion_hands_off_one_pinned_copy_and_excludes_acquisition_paths(tmp_path, monkeypatch):
    from dragontag.app.config import env
    from dragontag.app.db import session
    from dragontag.app.identify import musicbrainz
    from dragontag.app.ingest import pipeline, watcher
    from dragontag.app.library import scanner
    from dragontag.app.models import IncompleteAlbum, Job, LibraryFolder, Track

    staging, downloads, library = (tmp_path / name for name in ("staging", "downloads", "library"))
    for directory in (staging, downloads, library):
        directory.mkdir()
    incomplete = staging / ".incomplete"
    incomplete.mkdir()
    cfg = env()
    monkeypatch.setattr(cfg, "staging_path", staging)
    monkeypatch.setattr(cfg, "slskd_downloads_path", downloads)
    monkeypatch.setattr(cfg, "drop_path", staging)
    release_id, missing_id = str(uuid4()), str(uuid4())
    first = library / "first.wav"
    first.write_bytes(b"existing")
    with session() as s:
        folder = LibraryFolder(path=str(library), priority=900)
        s.add(folder)
        s.flush()
        folder_id = folder.id
        s.add(Track(
            path=str(first), library_folder_id=folder_id, album="The Album",
            mb_album_id=release_id, disc_num=1, track_num=1,
        ))
        s.commit()
    release = {
        "id": release_id, "medium-list": [{
            "position": 1, "track-count": 2, "track-list": [
                {"id": str(uuid4()), "position": 1, "recording": {"id": str(uuid4())}},
                {"id": missing_id, "position": 2, "length": 5000, "title": "A Song",
                 "recording": {"id": str(uuid4()), "artist-credit": [{"name": "The Artist"}]}},
            ],
        }],
    }
    monkeypatch.setattr(musicbrainz, "fetch_release", lambda _: release)
    remote = _response()
    item = remote["files"][0]
    item.update(filename="The Album/The Artist - A Song.wav", size=80044)
    transfers = {}

    def publish(request):
        directory = downloads / request["destination"]
        directory.mkdir(parents=True)
        path = directory / "A Song.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x00" * 80000)

    def download(**request):
        transfers[request["batch_id"]] = request
        return {"failures": []}

    polls = []

    def get_batch(key):
        request = transfers[key]
        polls.append(key)
        if len(polls) == 2:
            publish(request)
        return {"transfers": [{
            "username": request["username"], "filename": request["filename"],
            "size": request["size"], "state": "Completed, Succeeded",
        }]}

    client = SimpleNamespace(
        start_search=lambda _: str(uuid4()), search_responses=lambda *_: [remote],
        enqueue_download=download, get_batch=get_batch,
        http=SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(completion, "_client", lambda: client)
    monkeypatch.setattr(completion.time, "sleep", lambda _: None)
    monkeypatch.setattr(pipeline, "submit", lambda _: None)
    job_ids = []
    for expected in ({"queued": 1, "skipped": 0}, {"queued": 0, "skipped": 1}):
        with session() as s:
            task = Job(source_path=f"album:{folder_id}:{release_id}", kind=completion.KIND,
                       original_name="Complete album")
            s.add(task)
            s.flush()
            job_ids.append(task.id)
            s.commit()
        assert completion.run(folder_id, release_id, TaskCtx(job_ids[-1])) == expected

    staged, = staging.rglob("*.wav")
    original, = downloads.rglob("*.wav")
    assert len(transfers) == 1 and len(polls) == 2
    assert staged.read_bytes() == original.read_bytes()
    handler = watcher._Handler()
    assert handler._is_ignored(staged)
    assert handler._is_ignored(incomplete / "partial.wav")
    assert handler._is_ignored(original)
    assert not handler._is_ignored(staging / "manual-drop.wav")
    seen = []
    monkeypatch.setattr(
        scanner,
        "_flush_batch",
        lambda paths, _folder_id, ctx=None: seen.extend(paths),
    )
    assert scanner.scan_folder(tmp_path, folder_id) == 1
    assert seen == [first]
    with session() as s:
        job, = s.exec(select(Job).where(Job.source_path == str(staged))).all()
        assert job.candidates_json["pinned"]["release_track_id"] == missing_id
        assert pipeline._job_library_root(s, job) == library
        s.delete(job)
        for job_id in job_ids:
            s.delete(s.get(Job, job_id))
        for model in (Track, IncompleteAlbum):
            for row in s.exec(select(model).where(model.library_folder_id == folder_id)):
                s.delete(row)
        s.delete(s.get(LibraryFolder, folder_id))
        s.commit()
