"""The Completions page: live gap queries (lyrics/untagged/duplicates/tag
problems), snapshot sections (missing tracks via IncompleteAlbum, covers +
genres via HealthItem written by scan_health), section fragments, dismiss."""
import re
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

import dragontag.app.main as main_mod
from dragontag.app.db import session
from dragontag.app.library import actions
from dragontag.app.main import app, require_auth
from dragontag.app.models import HealthItem, IncompleteAlbum, LibraryFolder, Track


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


@pytest.fixture()
def folder(tmp_path):
    with session() as s:
        f = LibraryFolder(path=str(tmp_path), label="health-test")
        s.add(f)
        s.commit()
        s.refresh(f)
        fid = f.id
    yield fid, tmp_path
    with session() as s:
        for model in (Track, HealthItem, IncompleteAlbum):
            col = getattr(model, "library_folder_id")
            for row in s.exec(select(model).where(col == fid)).all():
                s.delete(row)
        row = s.get(LibraryFolder, fid)
        if row:
            s.delete(row)
        s.commit()


def _make_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 50)


def _track(fid, path: Path, **kw):
    with session() as s:
        t = Track(library_folder_id=fid, path=str(path), **kw)
        s.add(t)
        s.commit()
        s.refresh(t)
        return t.id


def _page_containing_track(client, section: str, track_id: int):
    for page in range(1, 101):
        body = client.get(
            f"/completions/section/{section}?page={page}&page_size=10"
        ).text
        ids = tuple(int(value) for value in re.findall(
            r'name="track_id" value="(\d+)"', body,
        ))
        if track_id in ids:
            return page, ids
    raise AssertionError(f"track {track_id} not found in {section} report pages")


def test_page_renders_with_summary_and_sections(client, folder):
    fid, root = folder
    _track(fid, root / "a.flac", title="Alpha", artist="A", album_artist="A",
           has_lyrics=False, mb_track_id=None, mb_album_id=None)

    resp = client.get("/completions")

    assert resp.status_code == 200
    names = ("missing-tracks", "duplicates", "no-lyrics", "covers",
             "genres", "untagged", "tag-problems")
    for name in names:
        assert f"/completions?section={name}" in resp.text
    active_reports = re.findall(r'id="sec-([^"]+)"', resp.text)
    assert len(active_reports) == 1
    assert active_reports[0] in names


def test_page_loads_only_the_selected_health_report(client):
    resp = client.get("/completions?section=duplicates")

    assert resp.status_code == 200
    assert 'id="sec-duplicates"' in resp.text
    assert resp.text.count('id="sec-') == 1
    for name in ("missing-tracks", "no-lyrics", "covers", "genres", "untagged", "tag-problems"):
        assert f'id="sec-{name}"' not in resp.text


def test_album_completion_button_and_post_are_gated_by_opt_in(
    client, folder, monkeypatch
):
    fid, _root = folder
    with session() as s:
        album = IncompleteAlbum(
            library_folder_id=fid,
            mb_album_id="release-id",
            album="Album",
            stale=False,
            inventory_complete=True,
            release_tracks_json=[{"status": "missing"}],
        )
        s.add(album)
        s.commit()
        s.refresh(album)
        album_id = album.id

    monkeypatch.setattr(main_mod.album_completion, "configured", lambda: False)
    disabled_page = client.get("/completions?section=missing-tracks")
    assert "Queue completion" not in disabled_page.text
    disabled_post = client.post(
        f"/library/incomplete/{album_id}/complete",
        headers={"HX-Request": "true"},
    )
    assert disabled_post.status_code == 204
    assert "disabled or not configured" in disabled_post.headers["HX-Trigger"]

    queued = []
    monkeypatch.setattr(main_mod.album_completion, "configured", lambda: True)
    monkeypatch.setattr(
        main_mod.album_completion,
        "queue",
        lambda folder_id, release_id, album: queued.append(
            (folder_id, release_id, album)
        ) or 987,
    )
    enabled_page = client.get("/completions?section=missing-tracks")
    assert "Queue completion" in enabled_page.text
    enabled_post = client.post(
        f"/library/incomplete/{album_id}/complete",
        headers={"HX-Request": "true"},
    )
    assert enabled_post.status_code == 204
    assert queued == [(fid, "release-id", "Album")]


def test_health_pagination_keeps_report_in_plain_and_htmx_links(client, folder):
    fid, root = folder
    for i in range(11):
        _track(
            fid, root / f"no-lyrics-{i}.flac", title=f"Song {i}",
            artist="A", has_lyrics=False,
        )

    resp = client.get("/completions?section=no-lyrics&page_size=10")

    assert resp.status_code == 200
    assert 'href="/completions?section=no-lyrics&amp;page=2&amp;page_size=10"' in resp.text
    assert 'hx-get="/completions?section=no-lyrics&amp;page=2&amp;page_size=10"' in resp.text
    assert 'hx-select="#health-report" hx-target="#health-report"' in resp.text


def test_no_lyrics_and_untagged_sections(client, folder):
    fid, root = folder
    _track(fid, root / "with.flac", title="HasLyrics", artist="A", album_artist="A",
           has_lyrics=True, mb_track_id="r1", mb_album_id="rel1")
    without_lyrics = _track(
        fid, root / "without.flac", title="NoLyricsSong", artist="A",
        album_artist="A", has_lyrics=False, mb_track_id="r2", mb_album_id="rel2",
    )
    untagged_id = _track(
        fid, root / "untagged.flac", title="UntaggedSong", artist="A",
        album_artist="A", has_lyrics=True,
    )

    no_lyrics = client.get("/completions/section/no-lyrics").text
    assert "NoLyricsSong" in no_lyrics
    assert "HasLyrics" not in no_lyrics
    assert "Fetch lyrics" in no_lyrics
    no_lyrics_page = client.get("/completions?section=no-lyrics").text

    untagged = client.get("/completions/section/untagged").text
    assert "UntaggedSong" in untagged
    assert "NoLyricsSong" not in untagged
    untagged_page = client.get("/completions?section=untagged").text
    assert "/completions/fix/no-lyrics" in no_lyrics
    assert "Fetch lyrics for this page" not in no_lyrics
    assert "Fetch lyrics for this page" in no_lyrics_page
    assert no_lyrics_page.index('id="page-action-no-lyrics"') < no_lyrics_page.index(
        'id="sec-no-lyrics"'
    )
    assert (
        f'name="track_ids" value="{without_lyrics}" form="page-action-no-lyrics"'
        in no_lyrics_page
    )
    assert "/completions/fix/untagged" in untagged
    assert "Re-tag untagged files on this page" not in untagged
    assert "Re-tag untagged files on this page" in untagged_page
    assert untagged_page.index('id="page-action-untagged"') < untagged_page.index(
        'id="sec-untagged"'
    )
    assert (
        f'name="track_ids" value="{untagged_id}" form="page-action-untagged"'
        in untagged_page
    )


def test_duplicates_section_groups_and_duration_gate(client, folder):
    fid, root = folder
    # Same MB recording id -> duplicate group regardless of tags.
    _track(fid, root / "d1.flac", title="Dup", artist="A", mb_track_id="same-rec", duration=100.0)
    _track(fid, root / "d2.flac", title="Dup", artist="A", mb_track_id="same-rec", duration=100.0)
    # Same artist/title but durations 100 vs 250 -> NOT a duplicate.
    _track(fid, root / "l1.flac", title="LiveTake", artist="B", duration=100.0)
    _track(fid, root / "l2.flac", title="LiveTake", artist="B", duration=250.0)

    body = client.get("/completions/section/duplicates").text
    assert "d1.flac" in body and "d2.flac" in body
    assert "LiveTake" not in body


def test_tag_problems_section(client, folder):
    fid, root = folder
    _track(fid, root / "broken.flac", title=None, artist="A", album_artist="A")

    body = client.get("/completions/section/tag-problems").text
    assert "missing title" in body
    assert "broken.flac" in body
    assert str(root / "broken.flac") in body


def test_scan_health_snapshot_and_dismiss(client, folder):
    fid, root = folder
    # Track with no genre and no art anywhere -> both categories.
    p1 = root / "Artist" / "Album" / "01.wav"
    _make_wav(p1)
    missing_cover = _track(
        fid, p1, title="Bare", artist="A", album="Album", album_artist="A",
    )
    # Track whose album dir has a cover.jpg -> genre finding only.
    p2 = root / "Artist" / "Covered" / "01.wav"
    _make_wav(p2)
    (p2.parent / "cover.jpg").write_bytes(b"img")
    missing_genre = _track(
        fid, p2, title="Covered", artist="A", album="Covered", album_artist="A",
    )

    out = actions.scan_health(fid)
    assert out["missing_genre"] == 2
    assert out["missing_cover"] == 1

    covers = client.get("/completions/section/covers").text
    assert "01.wav" in covers and "Covered" not in covers
    assert "/completions/fix/covers" in covers
    assert "Fetch covers for this page" not in covers
    covers_page = client.get("/completions?section=covers").text
    assert "Fetch covers for this page" in covers_page
    assert covers_page.index('id="page-action-covers"') < covers_page.index(
        'id="sec-covers"'
    )
    assert f'name="track_ids" value="{missing_cover}"' in covers
    assert (
        f'name="track_ids" value="{missing_cover}" form="page-action-covers"'
        in covers_page
    )
    genres = client.get("/completions/section/genres").text
    assert "Covered" in genres
    assert "/completions/fix/genres" in genres
    assert "Fix genres for this page" not in genres
    genres_page = client.get("/completions?section=genres").text
    assert "Fix genres for this page" in genres_page
    assert genres_page.index('id="page-action-genres"') < genres_page.index(
        'id="sec-genres"'
    )
    assert f'name="track_ids" value="{missing_genre}"' in genres
    assert (
        f'name="track_ids" value="{missing_genre}" form="page-action-genres"'
        in genres_page
    )

    # Delete-then-insert: fixing the cover and rescanning drops the stale row.
    (p1.parent / "cover.jpg").write_bytes(b"img")
    out = actions.scan_health(fid)
    assert out["missing_cover"] == 0
    with session() as s:
        rows = s.exec(select(HealthItem).where(
            HealthItem.library_folder_id == fid, HealthItem.category == "missing_cover"
        )).all()
    assert rows == []

    # Dismiss removes a single genre finding.
    with session() as s:
        row = s.exec(select(HealthItem).where(
            HealthItem.library_folder_id == fid, HealthItem.category == "missing_genre"
        )).first()
    resp = client.post(f"/completions/item/{row.id}/delete")
    assert resp.status_code == 303
    with session() as s:
        assert s.get(HealthItem, row.id) is None


def test_missing_tracks_section_uses_incomplete_albums(client, folder):
    fid, _root = folder
    with session() as s:
        s.add(IncompleteAlbum(
            library_folder_id=fid, mb_album_id="mb-1", album="Halfbum",
            artist="A", local_count=3, expected_count=10,
            missing_titles_json=["1-04. Ghost"],
        ))
        s.commit()

    body = client.get("/completions/section/missing-tracks").text
    assert "Halfbum" in body
    assert "1-04. Ghost" in body
    assert "musicbrainz.org/release/mb-1" in body
    assert "Refresh to enable completion" in body


def test_unknown_section_is_404(client):
    assert client.get("/completions/section/nope").status_code == 404


def test_cover_row_fix_uses_same_pagination_as_report(client, folder, monkeypatch):
    fid, root = folder
    track_id = _track(fid, root / "target.flac")
    with session() as s:
        s.add_all([
            HealthItem(category="missing_cover", library_folder_id=fid, path=f"/!{i}")
            for i in range(10)
        ])
        s.add(HealthItem(
            category="missing_cover", library_folder_id=fid,
            path=str(root / "target.flac"), track_id=track_id,
        ))
        s.commit()
    page, _ = _page_containing_track(client, "covers", track_id)
    started = []
    monkeypatch.setattr(main_mod.tasks, "run_task", lambda *args: started.append(args) or 123)

    response = client.post("/completions/fix/covers", data={
        "track_id": track_id, "page": page, "page_size": 10,
    })

    assert response.status_code == 303
    assert len(started) == 1


@pytest.mark.parametrize("url", [
    "/library?", "/queue?", "/queue?view=review&",
    "/completions?section=duplicates&", "/jobs/table?",
])
def test_paginated_lists_offer_requested_page_sizes(client, folder, url):
    fid, root = folder
    _track(fid, root / "page-size.flac")
    html = client.get(f"{url}page_size=250&folder_id={fid}").text
    assert re.search(r'<option value="250"\s+selected', html)
    for size in (10, 25, 50, 100):
        assert f'<option value="{size}"' in html


def test_page_fix_queues_only_matching_untagged_rows_on_that_page(
    client, folder, monkeypatch,
):
    fid, root = folder
    second = None
    for i in range(11):
        track_id = _track(
            fid, root / f"untagged-{i:02}.flac", title=f"Song {i}", artist="A",
            album_artist=f"health-{fid}", album=f"{i:02}",
        )
        if i == 10:
            second = track_id
    _track(
        fid, root / "tagged.flac", title="Tagged", artist="A",
        album_artist=f"health-{fid}", album="zz",
        mb_track_id="recording", mb_album_id="release",
    )
    started = []
    monkeypatch.setattr(
        main_mod, "_run_completions_fix",
        lambda issue, ids, ctx: started.append((issue, ids)),
    )

    def run_task(_kind, _name, fn):
        fn(None)
        return 123

    monkeypatch.setattr(main_mod.tasks, "run_task", run_task)
    page, displayed_ids = _page_containing_track(client, "untagged", second)
    response = client.post(
        "/completions/fix/untagged",
        data={
            "page_action": "1", "page": str(page), "page_size": "10",
            "track_ids": [str(track_id) for track_id in displayed_ids],
        },
    )

    assert response.status_code == 303
    assert started == [("untagged", displayed_ids)]


def test_health_page_fix_is_limited_to_its_category_and_page(client, folder, monkeypatch):
    fid, root = folder
    second = None
    with session() as s:
        for i in range(11):
            path = root / f"{i:02}.wav"
            track = Track(
                library_folder_id=fid, path=str(path), title=f"Song {i}", artist="A",
            )
            s.add(track)
            s.flush()
            s.add(HealthItem(
                category="missing_cover", library_folder_id=fid,
                track_id=track.id, path=str(path),
            ))
            if i == 10:
                second = track.id
        first = s.exec(
            select(Track.id).where(
                Track.library_folder_id == fid, Track.path == str(root / "00.wav")
            )
        ).one()
        s.add(HealthItem(
            category="missing_genre", library_folder_id=fid,
            track_id=first, path=str(root / "00.wav"),
        ))
        s.commit()

    started = []
    monkeypatch.setattr(
        main_mod, "_run_completions_fix",
        lambda issue, ids, ctx: started.append((issue, ids)),
    )

    def run_task(_kind, _name, fn):
        fn(None)
        return 123

    monkeypatch.setattr(main_mod.tasks, "run_task", run_task)
    page, displayed_ids = _page_containing_track(client, "covers", second)
    response = client.post(
        "/completions/fix/covers",
        data={
            "page_action": "1", "page": str(page), "page_size": "10",
            "track_ids": [str(track_id) for track_id in displayed_ids],
        },
    )

    assert response.status_code == 303
    assert started == [("covers", displayed_ids)]


def test_stale_page_fix_uses_submitted_ids_not_tracks_that_shifted_in(
    client, folder, monkeypatch,
):
    fid, root = folder
    track_ids = [
        _track(
            fid, root / f"stale-{i:02}.flac", title=f"Song {i}", artist="A",
            album_artist=f"stale-page-{fid}", album="Album", has_lyrics=False,
        )
        for i in range(21)
    ]
    page, displayed_ids = _page_containing_track(client, "no-lyrics", track_ids[0])
    changed_id = next(track_id for track_id in track_ids if track_id in displayed_ids)
    with session() as s:
        track = s.get(Track, changed_id)
        track.has_lyrics = True
        s.add(track)
        s.commit()

    started = []
    monkeypatch.setattr(
        main_mod, "_run_completions_fix",
        lambda issue, ids, ctx: started.append((issue, ids)),
    )
    monkeypatch.setattr(
        main_mod.tasks, "run_task",
        lambda _kind, _name, fn: fn(None) or 123,
    )

    response = client.post(
        "/completions/fix/no-lyrics",
        data={
            "page_action": "1", "page": str(page), "page_size": "10",
            "track_ids": [str(track_id) for track_id in displayed_ids],
        },
    )

    assert response.status_code == 303
    assert started == [(
        "no-lyrics",
        tuple(track_id for track_id in displayed_ids if track_id != changed_id),
    )]
    assert track_ids[-1] not in started[0][1]


def test_single_row_fix_rejects_a_track_outside_the_report_issue(client, folder, monkeypatch):
    fid, root = folder
    missing_lyrics = _track(
        fid, root / "without-lyrics.flac", title="Missing", artist="A",
        has_lyrics=False,
    )
    has_lyrics = _track(
        fid, root / "with-lyrics.flac", title="Present", artist="A",
        has_lyrics=True,
    )
    started = []
    monkeypatch.setattr(
        main_mod, "_run_completions_fix",
        lambda issue, ids, ctx: started.append((issue, ids)),
    )

    def run_task(_kind, _name, fn):
        fn(None)
        return 123

    monkeypatch.setattr(
        main_mod.tasks, "run_task", run_task,
    )

    valid_response = client.post(
        "/completions/fix/no-lyrics",
        data={"track_id": str(missing_lyrics)},
    )
    response = client.post(
        "/completions/fix/no-lyrics",
        data={"track_id": str(has_lyrics)},
    )

    assert valid_response.status_code == 303
    assert response.status_code == 303
    assert started == [("no-lyrics", (missing_lyrics,))]


def test_single_row_fix_rejects_same_issue_track_outside_current_page(
    client, folder, monkeypatch,
):
    fid, root = folder
    last_id = None
    for i in range(11):
        last_id = _track(
            fid, root / f"page-{i:02}.flac", title=f"Song {i}",
            artist="A", album_artist=f"health-page-{i:02}", has_lyrics=False,
        )
    started = []
    monkeypatch.setattr(
        main_mod, "_run_completions_fix",
        lambda issue, ids, ctx: started.append((issue, ids)),
    )
    monkeypatch.setattr(
        main_mod.tasks, "run_task", lambda _kind, _name, _fn: 123,
    )

    response = client.post(
        "/completions/fix/no-lyrics",
        data={"track_id": str(last_id), "page": "1", "page_size": "10"},
    )

    assert response.status_code == 303
    assert not started


def test_untagged_worker_rechecks_issue_and_protection(folder, monkeypatch):
    fid, root = folder
    allowed_path = root / "allowed.flac"
    protected_path = root / "protected.flac"
    already_tagged_path = root / "already-tagged.flac"
    for path in (allowed_path, protected_path, already_tagged_path):
        path.write_bytes(b"audio")
    allowed = _track(fid, allowed_path, mb_track_id=None, mb_album_id=None)
    protected = _track(
        fid, protected_path, mb_track_id=None, mb_album_id=None, protected=True,
    )
    already_tagged = _track(
        fid, already_tagged_path, mb_track_id="recording", mb_album_id="release",
    )
    enqueued = []
    submitted = []

    def enqueue(path, **kwargs):
        enqueued.append((path, kwargs))
        return SimpleNamespace(id=321)

    monkeypatch.setattr(main_mod.pipeline, "enqueue", enqueue)
    monkeypatch.setattr(main_mod.pipeline, "submit", submitted.append)
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=lambda _line: None,
    )

    result = main_mod._run_completions_fix(
        "untagged", (allowed, protected, already_tagged), ctx,
    )

    assert result == {"processed": 3, "queued": 1}
    assert enqueued == [(
        allowed_path, {"requeue_reviews": True, "manual_selection": True},
    )]
    assert submitted == [321]


def test_cover_fix_mutates_only_selected_tracks_cover_art(folder, monkeypatch):
    _fid, root = folder
    selected_path = root / "selected.wav"
    other_path = root / "other.wav"
    selected_path.write_bytes(b"audio")
    other_path.write_bytes(b"audio")
    selected = _track(
        _fid, selected_path, title="Selected", artist="A", mb_album_id="album-1",
    )
    _track(_fid, other_path, title="Other", artist="A", mb_album_id="album-2")
    written = []
    monkeypatch.setattr(
        "dragontag.app.tagging.coverart.fetch_for_release",
        lambda _album_id: SimpleNamespace(data=b"cover", mime="image/jpeg", width=500),
    )
    monkeypatch.setattr(actions, "_find_cover", lambda _path: None)
    monkeypatch.setattr(actions, "_read_embedded_picture", lambda _path: (None, None))
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_cover",
        lambda path, *_args: written.append(("embedded", path)),
    )
    monkeypatch.setattr(
        "dragontag.app.library.mover.write_cover_jpg",
        lambda path, *_args, **_kwargs: written.append(("sidecar", path)),
    )
    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(cover_min_overwrite_pixels=0),
    )
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=lambda _line: None,
    )

    result = main_mod._run_completions_fix("covers", (selected,), ctx)

    assert result == {"processed": 1, "fetched": 1}
    assert written == [("embedded", selected_path), ("sidecar", selected_path.parent)]


def test_genre_fix_only_writes_genre_for_selected_tracks(folder, monkeypatch):
    fid, root = folder
    selected_path = root / "selected.wav"
    other_path = root / "other.wav"
    selected_path.write_bytes(b"audio")
    other_path.write_bytes(b"audio")
    selected = _track(
        fid, selected_path, title="Selected", artist="A", mb_track_id="recording-1",
    )
    _track(fid, other_path, title="Other", artist="A", mb_track_id="recording-2")
    written = []
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_recording",
        lambda _mbid: {"tag-list": ["rock"]},
    )
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.derive_genres",
        lambda _tags: ["Rock"],
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_genre", lambda _path: None,
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_genre",
        lambda path, genres: written.append((path, genres)),
    )
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=lambda _line: None,
    )

    result = main_mod._run_completions_fix("genres", (selected,), ctx)

    assert result == {"processed": 1, "tagged": 1}
    assert written == [(selected_path, ["Rock"])]


def test_completions_genre_fix_logs_lookup_failures(folder, monkeypatch):
    fid, root = folder
    path = root / "lookup-fails.wav"
    path.write_bytes(b"audio")
    selected = _track(
        fid, path, title="Selected", artist="A", mb_track_id="recording-1",
        mb_release_group_id="release-group-1",
    )
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_recording",
        lambda _mbid: (_ for _ in ()).throw(RuntimeError("recording lookup failed")),
    )
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release_group",
        lambda _mbid: (_ for _ in ()).throw(RuntimeError("release-group lookup failed")),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_genre", lambda _path: None,
    )
    logs = []
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=logs.append,
    )

    result = main_mod._run_completions_fix("genres", (selected,), ctx)

    assert result == {"processed": 1, "tagged": 0}
    assert any("Recording genre lookup failed" in line for line in logs)
    assert any("Release-group genre lookup failed" in line for line in logs)
    assert logs[-1] == "Genres filled for 0/1 track(s)"


def test_health_lyrics_fix_does_not_swallow_task_cancellation(monkeypatch):
    def cancelled(*_args, **_kwargs):
        raise main_mod.tasks.TaskCancelled()

    monkeypatch.setattr(actions, "fetch_lyrics_for_track", cancelled)
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=lambda _line: None,
    )

    with pytest.raises(main_mod.tasks.TaskCancelled):
        main_mod._run_completions_fix("no-lyrics", (123,), ctx)


def test_health_lyrics_phase_precedes_missing_only_fetch(monkeypatch):
    events = []

    def fetch(track_id, *, ctx, only_missing=False):
        events.append(("fetch", track_id, only_missing))
        return "already_present"

    monkeypatch.setattr(actions, "fetch_lyrics_for_track", fetch)
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda message, **kwargs: events.append(("phase", message, kwargs)),
        progress=lambda *_args, **_kwargs: None,
        log=lambda _line: None,
    )

    main_mod._run_completions_fix("no-lyrics", (123,), ctx)

    assert events[0][0] == "phase"
    assert events[1] == ("fetch", 123, True)


def test_actions_keep_their_old_output_shapes(folder):
    fid, root = folder
    p = root / "x.flac"
    p.write_bytes(b"a")
    _track(fid, p, title="T", artist="A", album_artist="A")

    dup = actions.find_duplicates(fid)
    assert set(dup) == {"groups", "files"}
    val = actions.validate_tags(fid)
    assert set(val) == {"checked", "problems"}
