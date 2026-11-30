"""Review-queue per-item actions: skip, source deletion, and manual-tag apply.

Both answer htmx (in-place card removal + toast) and plain form posts. The
manual-apply path builds a TrackTags from hand-entered fields and runs the same
background commit as an MB match.
"""
import time
import types
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from dragontag.app.config import env
from dragontag.app.db import session
from dragontag.app.identify import musicbrainz as mbq  # noqa: F401 (kept parallel to other suites)
from dragontag.app.ingest import pipeline as pipeline_mod
from dragontag.app.main import app, require_auth
from dragontag.app.models import Job, JobStatus, LibraryFolder


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


def _review_job() -> int:
    with session() as s:
        j = Job(source_path="/tmp/song.flac", original_name="song.flac",
                status=JobStatus.needs_review)
        s.add(j)
        s.commit()
        s.refresh(j)
        return j.id


def test_review_deep_link_opens_outside_current_page(client):
    jid = _review_job()
    response = client.get(f"/queue?view=review&page=999&job_id={jid}")
    assert response.status_code == 200
    assert f'data-open-job-id="{jid}"' in response.text
    assert f'action="/review/{jid}/skip"' in response.text
    assert f'action="/review/{jid}/manual-apply"' in response.text


def test_plain_manual_error_renders_notice_in_returned_html(client):
    jid = _review_job()
    response = client.post(f"/review/{jid}/manual-apply", data={"title": ""})
    assert response.status_code == 303
    detail = client.get(response.headers["location"])
    assert 'role="alert"' in detail.text
    assert "Manual tag needs at least a title and an artist." in detail.text
    assert f'data-open-job-id="{jid}"' in detail.text


# ---- X / skip ----

def test_skip_marks_job_skipped_htmx(client):
    jid = _review_job()
    r = client.post(f"/review/{jid}/skip", headers={"HX-Request": "true"})
    assert r.status_code == 200  # empty body → htmx swaps the card out
    assert "showToast" in r.headers.get("HX-Trigger", "")
    with session() as s:
        assert s.get(Job, jid).status == JobStatus.skipped


def test_skip_non_review_is_error_toast(client):
    with session() as s:
        j = Job(source_path="/tmp/x.flac", original_name="x.flac", status=JobStatus.done)
        s.add(j)
        s.commit()
        s.refresh(j)
        jid = j.id
    r = client.post(f"/review/{jid}/skip", headers={"HX-Request": "true"})
    assert r.status_code == 204  # htmx does not swap on 204 → card stays
    with session() as s:
        assert s.get(Job, jid).status == JobStatus.done  # untouched


# ---- Delete listing ----

def test_delete_review_source_also_removes_lyric_sidecar(client):
    source = env().drop_path / f"review-delete-{uuid4().hex}.flac"
    sidecar = source.with_suffix(".lrc")
    source.write_bytes(b"audio")
    sidecar.write_text("lyrics", encoding="utf-8")
    with session() as s:
        job = Job(source_path=str(source), original_name=source.name, status=JobStatus.needs_review)
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id

    try:
        response = client.post(f"/review/{job_id}/delete", headers={"HX-Request": "true"})

        assert response.status_code == 200
        assert response.text == ""
        assert f"Deleted {source.name}" in response.headers["HX-Trigger"]
        assert not source.exists()
        assert not sidecar.exists()
        with session() as s:
            assert s.get(Job, job_id).status == JobStatus.skipped
    finally:
        source.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)


def test_queue_renders_delete_before_apply_for_each_review_item(client):
    job_id = _review_job()
    response = client.get(f"/queue?view=review&job_id={job_id}")
    assert response.status_code == 200
    start = response.text.index(f'id="review-delete-form-{job_id}"')
    apply = response.text.index('data-label="Apply"', start)
    assert response.text.index(">Delete</button>", start) < apply


# ---- manual-apply ----

@pytest.fixture()
def stub_commit(monkeypatch):
    captured: dict = {}

    def fake_commit(s, job, src, tags, *, score):
        captured["tags"] = tags
        job.status = JobStatus.done
        s.add(job)
        s.commit()

    monkeypatch.setattr(pipeline_mod, "_commit_tag_path", fake_commit)
    from dragontag.app.tagging import coverart
    monkeypatch.setattr(coverart, "fetch_for_release", lambda _release_id: None)
    return captured


def _wait(captured, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if "tags" in captured:
            return
        time.sleep(0.02)
    raise AssertionError("manual commit never captured tags")


def test_manual_apply_builds_tags_and_commits(client, stub_commit):
    jid = _review_job()
    r = client.post(
        f"/review/{jid}/manual-apply",
        data={"title": "My Song", "artist": "My Band", "album": "My Album",
              "track_num": "3", "track_total": "10"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    _wait(stub_commit)
    tags = stub_commit["tags"]
    assert tags.title == "My Song"
    assert tags.artist_display == "My Band"
    assert tags.album == "My Album"
    assert tags.album_artist_display == "My Band"  # falls back to artist
    assert tags.track == 3 and tags.track_total == 10


def test_single_apply_htmx_removes_card_and_backgrounds(client, stub_commit, monkeypatch):
    """htmx single apply returns an empty 200 (card swapped out) + toast and
    commits in the background rather than a blocking 303 redirect."""
    from dragontag.app.tagging.schema import TrackTags
    monkeypatch.setattr(
        mbq, "assemble_tags",
        lambda *, release_id, recording_id: TrackTags(title="T", track_total=1),
    )
    jid = _review_job()
    r = client.post(
        f"/review/{jid}/apply",
        data={"pick": "rec-id|rel-id"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert r.text == ""  # empty body → outerHTML swap removes the card
    assert "showToast" in r.headers.get("HX-Trigger", "")
    _wait(stub_commit)
    assert stub_commit["tags"].title == "T"


def test_pinned_album_review_apply_keeps_the_exact_release_track_id(
    client, stub_commit, monkeypatch
):
    from dragontag.app.tagging.schema import TrackTags

    calls = []
    monkeypatch.setattr(
        mbq,
        "assemble_tags",
        lambda **kwargs: calls.append(kwargs) or TrackTags(title="T", track_total=1),
    )
    pinned = {
        "release_id": "rel-id",
        "recording_id": "rec-id",
        "release_track_id": "release-track-id",
    }
    with session() as s:
        job = Job(
            source_path="/tmp/song.flac",
            original_name="song.flac",
            status=JobStatus.needs_review,
            candidates_json={
                "pinned": pinned,
                "items": [{
                    "release_id": "rel-id",
                    "recording_id": "rec-id",
                    "title": "T",
                    "score": 0.9,
                }],
            },
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        jid = job.id

    response = client.post(
        f"/review/{jid}/apply",
        data={"pick": "rec-id|rel-id"},
        headers={"HX-Request": "true"},
    )

    assert response.status_code == 200
    _wait(stub_commit)
    assert calls == [{
        "release_id": "rel-id",
        "recording_id": "rec-id",
        "release_track_id": "release-track-id",
    }]


def test_manual_apply_requires_title_and_artist(client, stub_commit):
    jid = _review_job()
    r = client.post(
        f"/review/{jid}/manual-apply",
        data={"title": "", "artist": "Band"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 204  # validation error toast, no swap
    assert "tags" not in stub_commit
    with session() as s:
        assert s.get(Job, jid).status == JobStatus.needs_review  # still in review


# ---- Round 3: multi-artist + extra fields ----


def test_manual_apply_multi_artist_writes_list_and_join(client, stub_commit):
    """Multiple `artist` values become a native multi-value list on the tags
    with the display fallback joined by the configured separator (`//` default)."""
    jid = _review_job()
    r = client.post(
        f"/review/{jid}/manual-apply",
        data={
            "title": "Song",
            "artist": ["Alice", "Bob"],
            "album_artist": ["Alice", "Bob"],
        },
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    _wait(stub_commit)
    tags = stub_commit["tags"]
    assert tags.artists == ["Alice", "Bob"]
    assert tags.artist_display == "Alice//Bob"
    assert tags.album_artists == ["Alice", "Bob"]
    assert tags.album_artist_display == "Alice//Bob"


def test_manual_apply_extra_fields_land_on_tags(client, stub_commit):
    """Date / release_type / advisory / genre from the manual form land on the
    TrackTags before commit."""
    jid = _review_job()
    r = client.post(
        f"/review/{jid}/manual-apply",
        data={
            "title": "T", "artist": "A",
            "date": "1999-05-01", "release_type": "EP",
            "advisory": "1", "genres": "Jazz",
        },
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    _wait(stub_commit)
    tags = stub_commit["tags"]
    assert tags.date == "1999-05-01"
    assert tags.release_type == "EP"
    assert tags.advisory == 1
    assert tags.genres == ["Jazz"]


# ---- Round 3: bulk apply with per-job manual fields ----


def test_bulk_apply_enqueues_manual_steps(client, stub_commit, monkeypatch):
    """When a selected card carries `manual_{id}_title` + `manual_{id}_artist`,
    the bulk-apply route builds a manual step for it (not an MB pick)."""
    from dragontag.app import main as main_mod

    monkeypatch.setattr(main_mod.tasks, "run_chain", lambda *_args: 123)
    jid1 = _review_job()
    jid2 = _review_job()
    r = client.post(
        "/review/bulk-apply",
        data={
            "job_ids": [str(jid1), str(jid2)],
            f"manual_{jid1}_title": "S1",
            f"manual_{jid1}_artist": ["A1", "A2"],
            f"manual_{jid1}_release_type": "Album",
            f"manual_{jid2}_title": "S2",
            f"manual_{jid2}_artist": "B",
        },
        headers={"HX-Request": "true"},
    )
    # Empty 200 with HX-Trigger carrying reviewApplied ids; JS removes cards.
    assert r.status_code == 200
    trigger = r.headers.get("HX-Trigger", "")
    assert "reviewApplied" in trigger
    assert str(jid1) in trigger and str(jid2) in trigger


# ---- Round 3: MB search rename + empty-state hint ----


def test_mb_search_hint_shown_when_nothing_entered(client):
    r = client.get("/api/mb-search", params={"job_id": 0})
    assert r.status_code == 200
    assert "Enter a title" in r.text  # empty-state hint from _mb_search_results.html


def test_mb_search_accepts_mb_prefixed_params(client, monkeypatch):
    """The rename to mb_title / mb_artist / mb_album keeps the route wired: a
    populated mb_title round-trips into search_candidates."""
    from dragontag.app.identify import musicbrainz as mbq_mod

    calls: dict = {}

    def fake_search(title, artist=None, album=None, limit=10, raise_on_error=False):
        calls["title"] = title
        calls["artist"] = artist
        return []

    monkeypatch.setattr(mbq_mod, "search_candidates", fake_search)
    r = client.get(
        "/api/mb-search",
        params={"mb_title": "Foo", "mb_artist": "Bar", "job_id": 0},
    )
    assert r.status_code == 200
    assert calls == {"title": "Foo", "artist": "Bar"}
    assert "No results" in r.text


def test_queue_mb_search_is_isolated_from_apply_form_htmx_attributes(client):
    jid = _review_job()
    r = client.get(f"/queue?view=review&job_id={jid}")
    assert r.status_code == 200
    button = r.text.split(f'id="mb-search-btn-{jid}"', 1)[1].split("</button>", 1)[0]
    assert 'hx-disinherit="*"' in button
    assert 'hx-get="/api/mb-search"' in button
    assert 'hx-params="mb_title, mb_artist, mb_album, mb_mbid, job_id"' in button
    assert f'hx-target="#mb-results-{jid}"' in button
    assert 'hx-swap="innerHTML"' in button
    assert 'hx-disabled-elt="this"' in button
    assert f'hx-include="#mb-search-{jid} input"' in button


def test_library_queues_multiple_selected_actions(client, monkeypatch, tmp_path):
    from dragontag.app import main as main_mod
    from dragontag.app.library import actions

    with session() as s:
        folder = LibraryFolder(path=str(tmp_path), label="test")
        s.add(folder)
        s.commit()
        s.refresh(folder)
        folder_id = folder.id

    queued = []
    monkeypatch.setattr(main_mod.tasks, "run_task", lambda kind, name, fn: queued.append((kind, name, fn)))
    monkeypatch.setitem(actions.LIBRARY_ACTIONS, "test_one", ("Test one", "", lambda folder_id, ctx=None: None))
    monkeypatch.setitem(actions.LIBRARY_ACTIONS, "test_two", ("Test two", "", lambda folder_id, ctx=None: None))

    try:
        r = client.post(
            "/library/actions",
            data={"folder_id": str(folder_id), "action_keys": ["test_one", "test_two", "test_one"]},
        )
        assert r.status_code == 303
        assert [item[0] for item in queued] == ["test_one", "test_two"]
        assert f"folder_id={folder_id}" in r.headers["location"]
        assert "Queued+2+library+action%28s%29" in r.headers["location"]
    finally:
        with session() as s:
            row = s.get(LibraryFolder, folder_id)
            if row:
                s.delete(row)
                s.commit()


def test_library_actions_requires_a_selection(client, monkeypatch):
    from dragontag.app import main as main_mod

    calls = []
    monkeypatch.setattr(main_mod.tasks, "run_task", lambda *args: calls.append(args))
    r = client.post("/library/actions", data={"folder_id": "42"})
    assert r.status_code == 303
    assert calls == []
    assert "dt_level=error" in r.headers["location"]
