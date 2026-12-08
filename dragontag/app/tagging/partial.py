"""Partial (field-only) tag updates using direct mutagen access.

Unlike the full TrackTags writers that replace all tags, these helpers update
a single field while leaving every other tag on the file untouched. Used by
the Library individual-action routes (fetch lyrics only, tag advisories only,
fetch cover art only, backfill genres only).

All mutations go through ``atomic_inplace`` so a crash mid-save can never
corrupt the original audio file.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from ..identify.artist_split import split_multi_artist
from .writers._atomic import atomic_inplace


def _suffix(path: Path) -> str:
    return path.suffix.lower()


def advisory_to_rtng(advisory: int) -> int:
    """Map dragontag's advisory (0=clean, 1=explicit) to the iTunes ``rtng``
    scale, where 2 means clean and 0 means "no advisory" — writing our raw 0
    would make iTunes/Apple Music drop the Clean badge entirely."""
    return 1 if advisory else 2


def _ttml_replacement(value: str, repair) -> str | None:
    repaired = repair(value)
    return repaired if repaired != value else None


def _repair_text_values(values, repair) -> tuple[list, int]:
    updated = list(values)
    changed = 0
    for index, value in enumerate(values):
        if isinstance(value, str):
            replacement = _ttml_replacement(value, repair)
            if replacement is not None:
                updated[index] = replacement
                changed += 1
    return updated, changed


def _repair_flac_ttml(path: Path, repair, apply: bool) -> int:
    from mutagen.flac import FLAC

    audio = FLAC(str(path))
    changed = 0
    for key in ("LYRICS_TTML", "LYRICS", "UNSYNCEDLYRICS"):
        values = audio.get(key)
        if not values:
            continue
        updated, count = _repair_text_values(values, repair)
        if count:
            changed += count
            if apply:
                audio[key] = updated
    if apply and changed:
        audio.save()
    return changed


def _repair_id3_ttml(path: Path, suffix: str, repair, apply: bool) -> int:
    import mutagen.id3 as id3
    from mutagen.mp3 import MP3
    from mutagen.wave import WAVE

    try:
        # Mutagen's version translation can drop unrelated legacy frames.
        audio = (MP3 if suffix == ".mp3" else WAVE)(str(path), translate=False)
    except id3.ID3UnsupportedVersionError:
        return 0
    tags = audio.tags
    if tags is None:
        return 0
    version = tags.version[1]
    if tags.version[0] != 2 or version not in (3, 4):
        return 0

    changed = 0
    for frame in tags.getall("TXXX"):
        if frame.desc.casefold() != "lyrics_ttml":
            continue
        updated, count = _repair_text_values(frame.text, repair)
        if count:
            changed += count
            if apply:
                frame.text = updated
    for frame in tags.getall("USLT"):
        replacement = _ttml_replacement(frame.text, repair)
        if replacement is not None:
            changed += 1
            if apply:
                frame.text = replacement
    if apply and changed:
        audio.save(str(path), v2_version=version, v23_sep=None)
    return changed


def _repair_mp4_ttml(path: Path, repair, apply: bool) -> int:
    from mutagen.mp4 import MP4

    audio = MP4(str(path))
    if audio.tags is None:
        return 0
    changed = 0
    for key in ("----:com.apple.iTunes:LYRICS_TTML", "\xa9lyr"):
        values = audio.tags.get(key)
        if not values:
            continue
        updated = list(values)
        count = 0
        for index, value in enumerate(values):
            was_bytes = isinstance(value, bytes)
            try:
                text = value.decode("utf-8") if was_bytes else value
            except UnicodeDecodeError:
                continue
            if not isinstance(text, str):
                continue
            replacement = _ttml_replacement(text, repair)
            if replacement is None:
                continue
            if was_bytes:
                encoded = replacement.encode("utf-8")
                if hasattr(value, "dataformat"):
                    updated[index] = type(value)(
                        encoded, dataformat=value.dataformat
                    )
                else:
                    updated[index] = encoded
            else:
                updated[index] = replacement
            count += 1
        if count:
            changed += count
            if apply:
                audio.tags[key] = updated
    if apply and changed:
        audio.save()
    return changed


def repair_embedded_ttml(path: Path) -> int:
    """Repair paragraph starts in TTML payloads stored in audio tags.

    The caller holds the path lock. A read-only pass avoids staging no-op files;
    a post-error read distinguishes a failed pre-replace write from a completed
    replace whose directory fsync failed.
    """
    suffix = _suffix(path)
    if suffix not in (".flac", ".mp3", ".wav", ".m4a", ".mp4"):
        return 0
    from .lyrics_format import repair_ttml_paragraph_starts

    def update(target: Path, apply: bool) -> int:
        if suffix == ".flac":
            return _repair_flac_ttml(target, repair_ttml_paragraph_starts, apply)
        if suffix in (".mp3", ".wav"):
            return _repair_id3_ttml(
                target, suffix, repair_ttml_paragraph_starts, apply
            )
        return _repair_mp4_ttml(target, repair_ttml_paragraph_starts, apply)

    expected = update(path, False)
    if not expected:
        return 0

    original_mtime_ns = path.stat().st_mtime_ns
    try:
        with atomic_inplace(path) as tmp:
            changed = update(tmp, True)
            if changed != expected:
                raise RuntimeError("embedded TTML changed while repairing")
            mtime_ns = max(time.time_ns(), original_mtime_ns + 1)
            os.utime(tmp, ns=(tmp.stat().st_atime_ns, mtime_ns))
    except Exception:
        if update(path, False) == 0:
            return expected
        raise
    return expected


def write_lyrics(
    path: Path,
    lyrics: str,
    advisory: int | None = None,
    lyrics_ttml: str | None = None,
) -> None:
    """Embed readable lyrics, optional TTML timing, and advisory in-place."""
    s = _suffix(path)
    with atomic_inplace(path) as tmp:
        if s == ".flac":
            from mutagen.flac import FLAC
            f = FLAC(str(tmp))
            f["LYRICS"] = [lyrics]
            f.pop("UNSYNCEDLYRICS", None)
            if lyrics_ttml:
                f["LYRICS_TTML"] = [lyrics_ttml]
            else:
                f.pop("LYRICS_TTML", None)
            if advisory is not None:
                f["ITUNESADVISORY"] = [str(advisory)]
            f.save()
        elif s in (".mp3", ".wav"):
            import mutagen.id3 as _id3
            from mutagen.mp3 import MP3
            from mutagen.wave import WAVE
            cls = MP3 if s == ".mp3" else WAVE
            f = cls(str(tmp))
            if f.tags is None:
                f.add_tags()
            f.tags.delall("USLT")
            f.tags.delall("SYLT")
            f.tags.delall("TXXX:LYRICS_TTML")
            f.tags.add(_id3.USLT(encoding=3, lang="eng", desc="", text=lyrics))
            if lyrics_ttml:
                from .lyrics_format import ttml_to_id3_items

                f.tags.add(
                    _id3.TXXX(encoding=3, desc="LYRICS_TTML", text=[lyrics_ttml])
                )
                timed_items = ttml_to_id3_items(lyrics_ttml)
                if timed_items:
                    f.tags.add(
                        _id3.SYLT(
                            encoding=3, lang="eng", format=2, type=1, text=timed_items
                        )
                    )
            if advisory is not None:
                f.tags.delall("TXXX:ITUNESADVISORY")
                f.tags.add(_id3.TXXX(encoding=3, desc="ITUNESADVISORY", text=[str(advisory)]))
            f.save()
        elif s in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4
            f = MP4(str(tmp))
            if f.tags is None:
                f.add_tags()
            f.tags["\xa9lyr"] = [lyrics]
            ttml_key = "----:com.apple.iTunes:LYRICS_TTML"
            if lyrics_ttml:
                f.tags[ttml_key] = [lyrics_ttml.encode("utf-8")]
            else:
                f.tags.pop(ttml_key, None)
            if advisory is not None:
                f.tags["rtng"] = [advisory_to_rtng(advisory)]
            f.save()


def write_basic_tags(
    path: Path,
    *,
    title: str | None,
    artist: str | None,
    album: str | None,
    album_artist: str | None,
    track: int | None,
    track_total: int | None,
    disc: int | None,
    disc_total: int | None,
    clear_blanks: bool = False,
) -> None:
    """Update only title/artist/album/album_artist/track/disc numbering.

    Unlike the full ``TrackTags`` writers (which rebuild every tag), this
    touches just these fields and leaves genres, dates, MusicBrainz ids,
    lyrics, etc. untouched — used by the library track-edit menu for quick
    manual corrections where the form doesn't expose the rest of the schema.

    By default blank/``None`` fields are left as-is on the file (not cleared)
    — partial callers like the album-consistency patch pass only the fields
    they mean to change. ``clear_blanks=True`` inverts that for callers whose
    form always posts every field pre-filled (the track-edit modal): a blank
    there is a deliberate deletion, and the file tag must be removed too or
    the next scan silently resurrects the value into the DB.
    """
    s = _suffix(path)
    track_str = (
        f"{track:02d}/{track_total:02d}" if track and track_total
        else (f"{track:02d}" if track else None)
    )
    disc_str = (
        f"{disc:02d}/{disc_total:02d}" if disc and disc_total
        else (f"{disc:02d}" if disc else None)
    )
    with atomic_inplace(path) as tmp:
        if s == ".flac":
            from mutagen.flac import FLAC
            f = FLAC(str(tmp))

            def _set(values: list[str] | None, *keys: str) -> None:
                # First key is the canonical one we write; on clear, every
                # alias is dropped so no stale variant survives.
                if values:
                    f[keys[0]] = values
                elif clear_blanks:
                    for k in keys:
                        f.pop(k, None)

            _set([title] if title else None, "TITLE")
            _set(split_multi_artist(artist) if artist else None, "ARTIST")
            _set([album] if album else None, "ALBUM")
            _set(
                split_multi_artist(album_artist) if album_artist else None,
                "album_artist", "ALBUMARTIST",
            )
            _set([track_str] if track_str else None, "track", "TRACKNUMBER")
            if track_total:
                f["TRACKTOTAL"] = [str(track_total)]
                f["TOTALTRACKS"] = [str(track_total)]
            elif clear_blanks:
                f.pop("TRACKTOTAL", None)
                f.pop("TOTALTRACKS", None)
            _set([disc_str] if disc_str else None, "disc", "DISCNUMBER")
            if disc_total:
                f["DISCTOTAL"] = [str(disc_total)]
                f["TOTALDISCS"] = [str(disc_total)]
            elif clear_blanks:
                f.pop("DISCTOTAL", None)
                f.pop("TOTALDISCS", None)
            f.save()
        elif s in (".mp3", ".wav"):
            import mutagen.id3 as _id3
            from mutagen.mp3 import MP3
            from mutagen.wave import WAVE
            cls = MP3 if s == ".mp3" else WAVE
            f = cls(str(tmp))
            if f.tags is None:
                f.add_tags()

            def _set_frame(frame: str, values: list[str] | None, frame_cls) -> None:
                if values:
                    f.tags.setall(frame, [frame_cls(encoding=3, text=values)])
                elif clear_blanks:
                    f.tags.delall(frame)

            _set_frame("TIT2", [title] if title else None, _id3.TIT2)
            _set_frame("TPE1", split_multi_artist(artist) if artist else None, _id3.TPE1)
            _set_frame("TALB", [album] if album else None, _id3.TALB)
            _set_frame("TPE2", split_multi_artist(album_artist) if album_artist else None, _id3.TPE2)
            _set_frame("TRCK", [track_str] if track_str else None, _id3.TRCK)
            _set_frame("TPOS", [disc_str] if disc_str else None, _id3.TPOS)
            f.save()
        elif s in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4
            f = MP4(str(tmp))
            if f.tags is None:
                f.add_tags()

            def _set_atom(atom: str, values: list | None) -> None:
                if values:
                    f.tags[atom] = values
                elif clear_blanks:
                    f.tags.pop(atom, None)

            _set_atom("\xa9nam", [title] if title else None)
            _set_atom("\xa9ART", split_multi_artist(artist) if artist else None)
            _set_atom("\xa9alb", [album] if album else None)
            _set_atom("aART", split_multi_artist(album_artist) if album_artist else None)

            def _set_pair(atom: str, num: int | None, total: int | None) -> None:
                # trkn/disk are a single (number, total) tuple, so an edit to
                # one half must preserve the other — writing (num, 0) here
                # used to silently destroy an existing total.
                if clear_blanks:
                    if num is None and total is None:
                        f.tags.pop(atom, None)
                    else:
                        f.tags[atom] = [(num or 0, total or 0)]
                elif num is not None or total is not None:
                    current = (f.tags.get(atom) or [(0, 0)])[0]
                    f.tags[atom] = [
                        (
                            num if num is not None else current[0],
                            total if total is not None else current[1],
                        )
                    ]

            _set_pair("trkn", track, track_total)
            _set_pair("disk", disc, disc_total)
            f.save()


def write_album_link_tags(
    path: Path,
    *,
    album: str | None,
    album_artist: str | None,
    disc_total: int | None,
    track_total: int | None,
    mb_album_id: str | None,
    mb_release_group_id: str | None,
) -> None:
    """Inherit album-shared fields from another track onto ``path``.

    Used by the "link to album" picker to fold an orphan/mistagged single
    into an album the user already has in the library. Touches only the
    album-level fields — the track's own title/artist/track number are left
    untouched. Blank/``None`` fields are left as-is on the file.
    """
    s = _suffix(path)
    with atomic_inplace(path) as tmp:
        if s == ".flac":
            from mutagen.flac import FLAC
            f = FLAC(str(tmp))
            if album:
                f["ALBUM"] = [album]
            if album_artist:
                f["album_artist"] = split_multi_artist(album_artist)
            if track_total:
                f["TRACKTOTAL"] = [str(track_total)]
                f["TOTALTRACKS"] = [str(track_total)]
            if disc_total:
                f["DISCTOTAL"] = [str(disc_total)]
                f["TOTALDISCS"] = [str(disc_total)]
            if mb_album_id:
                f["MUSICBRAINZ_ALBUMID"] = [mb_album_id]
            if mb_release_group_id:
                f["MUSICBRAINZ_RELEASEGROUPID"] = [mb_release_group_id]
            f.save()
        elif s in (".mp3", ".wav"):
            import mutagen.id3 as _id3
            from mutagen.mp3 import MP3
            from mutagen.wave import WAVE
            cls = MP3 if s == ".mp3" else WAVE
            f = cls(str(tmp))
            if f.tags is None:
                f.add_tags()
            if album:
                f.tags.setall("TALB", [_id3.TALB(encoding=3, text=[album])])
            if album_artist:
                f.tags.setall("TPE2", [_id3.TPE2(encoding=3, text=split_multi_artist(album_artist))])
            if track_total:
                cur_trck = f.tags.getall("TRCK")
                cur_track = cur_trck[0].text[0].split("/")[0] if cur_trck else "0"
                f.tags.setall("TRCK", [_id3.TRCK(encoding=3, text=[f"{cur_track}/{track_total}"])])
            if disc_total:
                cur_tpos = f.tags.getall("TPOS")
                cur_disc = cur_tpos[0].text[0].split("/")[0] if cur_tpos else "0"
                f.tags.setall("TPOS", [_id3.TPOS(encoding=3, text=[f"{cur_disc}/{disc_total}"])])
            # Drop the full writers' underscore-style frames too — otherwise a
            # previously pipeline-tagged file ends up carrying two conflicting
            # album ids under different TXXX descriptions.
            if mb_album_id:
                f.tags.delall("TXXX:MusicBrainz Album Id")
                f.tags.delall("TXXX:MUSICBRAINZ_ALBUMID")
                f.tags.add(_id3.TXXX(encoding=3, desc="MusicBrainz Album Id", text=[mb_album_id]))
            if mb_release_group_id:
                f.tags.delall("TXXX:MusicBrainz Release Group Id")
                f.tags.delall("TXXX:MUSICBRAINZ_RELEASEGROUPID")
                f.tags.add(_id3.TXXX(encoding=3, desc="MusicBrainz Release Group Id", text=[mb_release_group_id]))
            f.save()
        elif s in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4
            f = MP4(str(tmp))
            if f.tags is None:
                f.add_tags()
            if album:
                f.tags["\xa9alb"] = [album]
            if album_artist:
                f.tags["aART"] = split_multi_artist(album_artist)
            # Truthiness, not ``is not None``: a total of 0 means "unknown"
            # (same convention as the FLAC/ID3 branches above and the MP4
            # writer) — writing it would destroy the file's existing total.
            if track_total:
                cur_trkn = f.tags.get("trkn", [(0, 0)])
                f.tags["trkn"] = [(cur_trkn[0][0], track_total)]
            if disc_total:
                cur_disk = f.tags.get("disk", [(0, 0)])
                f.tags["disk"] = [(cur_disk[0][0], disc_total)]
            # Same duplicate-id guard as the ID3 branch, for the full writers'
            # underscore-style freeform atoms.
            if mb_album_id:
                f.tags.pop("----:com.apple.iTunes:MUSICBRAINZ_ALBUMID", None)
                f.tags["----:com.apple.iTunes:MusicBrainz Album Id"] = [mb_album_id.encode("utf-8")]
            if mb_release_group_id:
                f.tags.pop("----:com.apple.iTunes:MUSICBRAINZ_RELEASEGROUPID", None)
                f.tags["----:com.apple.iTunes:MusicBrainz Release Group Id"] = [mb_release_group_id.encode("utf-8")]
            f.save()


def write_advisory(path: Path, advisory: int) -> None:
    """Write only the explicit-content advisory flag."""
    s = _suffix(path)
    with atomic_inplace(path) as tmp:
        if s == ".flac":
            from mutagen.flac import FLAC
            f = FLAC(str(tmp))
            f["ITUNESADVISORY"] = [str(advisory)]
            f.save()
        elif s in (".mp3", ".wav"):
            import mutagen.id3 as _id3
            from mutagen.mp3 import MP3
            from mutagen.wave import WAVE
            cls = MP3 if s == ".mp3" else WAVE
            f = cls(str(tmp))
            if f.tags is None:
                f.add_tags()
            f.tags.delall("TXXX:ITUNESADVISORY")
            f.tags.add(_id3.TXXX(encoding=3, desc="ITUNESADVISORY", text=[str(advisory)]))
            f.save()
        elif s in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4
            f = MP4(str(tmp))
            if f.tags is None:
                f.add_tags()
            f.tags["rtng"] = [advisory_to_rtng(advisory)]
            f.save()


def write_genre(path: Path, genres: list[str]) -> None:
    """Write only the multi-value GENRE field, leaving every other tag intact.

    Blank/whitespace values are dropped; an empty result is a no-op (we never
    clear an existing genre from here — the "Fix genres" action only backfills).
    """
    genres = [g for g in (v.strip() for v in genres) if g]
    if not genres:
        return
    s = _suffix(path)
    with atomic_inplace(path) as tmp:
        if s == ".flac":
            from mutagen.flac import FLAC
            f = FLAC(str(tmp))
            f["GENRE"] = genres
            f.save()
        elif s in (".mp3", ".wav"):
            import mutagen.id3 as _id3
            from mutagen.mp3 import MP3
            from mutagen.wave import WAVE
            cls = MP3 if s == ".mp3" else WAVE
            f = cls(str(tmp))
            if f.tags is None:
                f.add_tags()
            f.tags.delall("TCON")
            f.tags.add(_id3.TCON(encoding=3, text=genres))
            f.save()
        elif s in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4
            f = MP4(str(tmp))
            if f.tags is None:
                f.add_tags()
            f.tags["\xa9gen"] = genres
            f.save()


def read_genre(path: Path) -> list[str]:
    """Read embedded GENRE values from ``path``; blank/whitespace count as absent."""
    s = _suffix(path)
    raw: list[str] = []
    if s == ".flac":
        from mutagen.flac import FLAC
        f = FLAC(str(path))
        raw = list(f.get("GENRE") or [])
    elif s in (".mp3", ".wav"):
        from mutagen.mp3 import MP3
        from mutagen.wave import WAVE
        cls = MP3 if s == ".mp3" else WAVE
        f = cls(str(path))
        if f.tags:
            for frame in f.tags.getall("TCON"):
                raw.extend(frame.text)
    elif s in (".m4a", ".mp4"):
        from mutagen.mp4 import MP4
        f = MP4(str(path))
        raw = list((f.tags or {}).get("\xa9gen") or [])
    return [g for g in (str(x).strip() for x in raw) if g]


def read_lyrics_bundle(path: Path) -> tuple[str | None, str | None]:
    """Read readable lyrics and TTML from ``path`` without a full tag parse."""
    s = _suffix(path)
    if s == ".flac":
        from mutagen.flac import FLAC
        f = FLAC(str(path))
        lyrics_values = f.get("LYRICS") or f.get("lyrics") or f.get("UNSYNCEDLYRICS")
        ttml_values = f.get("LYRICS_TTML") or f.get("lyrics_ttml")
        lyrics = str(lyrics_values[0]) if lyrics_values else None
        ttml = str(ttml_values[0]) if ttml_values else None
    elif s in (".mp3", ".wav"):
        from mutagen.mp3 import MP3
        from mutagen.wave import WAVE
        cls = MP3 if s == ".mp3" else WAVE
        f = cls(str(path))
        if not f.tags:
            return None, None
        uslt = f.tags.getall("USLT")
        lyrics = uslt[0].text if uslt else None
        ttml = None
        for frame in f.tags.getall("TXXX"):
            if str(getattr(frame, "desc", "")).casefold() == "lyrics_ttml":
                values = getattr(frame, "text", [])
                if values:
                    ttml = str(values[0])
                    break
        sylt_frames = f.tags.getall("SYLT")
        if sylt_frames and (not lyrics or not ttml):
            from .lyrics_format import timed_items_to_ttml

            pairs = []
            for text, timestamp in (sylt_frames[0].text or []):
                try:
                    timestamp = int(timestamp)
                except (TypeError, ValueError):
                    continue
                if str(text).strip():
                    pairs.append((str(text), timestamp))
            if not ttml and getattr(sylt_frames[0], "format", 2) == 2:
                ttml = timed_items_to_ttml(pairs)
            if not lyrics:
                lyrics = " ".join(text for text, _ in pairs) or None
    elif s in (".m4a", ".mp4"):
        from mutagen.mp4 import MP4
        f = MP4(str(path))
        values = (f.tags or {}).get("\xa9lyr")
        lyrics = str(values[0]) if values else None
        ttml_values = (f.tags or {}).get("----:com.apple.iTunes:LYRICS_TTML")
        ttml = _decode_text(ttml_values[0]) if ttml_values else None
    else:
        return None, None

    if lyrics and _looks_like_ttml(lyrics):
        ttml = ttml or lyrics
        from .lyrics_format import ttml_to_plain_text

        lyrics = ttml_to_plain_text(lyrics) or lyrics
    if ttml and not lyrics:
        from .lyrics_format import ttml_to_plain_text

        lyrics = ttml_to_plain_text(ttml) or None
    return lyrics, ttml


def has_ambiguous_sylt_timing(path: Path, ttml: str | None = None) -> bool:
    """Preserve SYLT timing unless it agrees with an explicit line-timed TTML."""
    suffix = _suffix(path)
    if suffix not in (".mp3", ".wav"):
        return False
    from mutagen.mp3 import MP3
    from mutagen.wave import WAVE

    audio = (MP3 if suffix == ".mp3" else WAVE)(str(path))
    tags = audio.tags
    frames = tags.getall("SYLT") if tags else []
    if not frames:
        return False
    from .lyrics_format import ttml_has_valid_line_timing, ttml_to_id3_items

    if (
        len(frames) != 1
        or getattr(frames[0], "format", 2) != 2
        or not ttml_has_valid_line_timing(ttml)
    ):
        return True
    items = []
    for text, timestamp in frames[0].text or []:
        try:
            timestamp = int(timestamp)
        except (TypeError, ValueError):
            return True
        if not isinstance(text, str) or not text.strip():
            return True
        items.append((text.strip(), timestamp))
    return not items or items != ttml_to_id3_items(ttml)


def read_lyrics(path: Path) -> str | None:
    """Read readable lyrics, including lyrics carried only as TTML or ID3 SYLT."""
    return read_lyrics_bundle(path)[0]


def _decode_text(value) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


def _looks_like_ttml(value: str) -> bool:
    return "<tt" in value[:500].lower()


def write_cover(path: Path, data: bytes, mime: str = "image/jpeg") -> None:
    """Embed cover art bytes into ``path``."""
    # Resize through the same cap the full writers use so the "Fetch cover art"
    # action doesn't embed full-resolution (often 1500px+) CAA images.
    from .writers._id3common import _cap_cover
    data, mime = _cap_cover(data, mime)
    s = _suffix(path)
    with atomic_inplace(path) as tmp:
        if s == ".flac":
            from mutagen.flac import FLAC, Picture
            f = FLAC(str(tmp))
            f.clear_pictures()
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.data = data
            f.add_picture(pic)
            f.save()
        elif s in (".mp3", ".wav"):
            import mutagen.id3 as _id3
            from mutagen.mp3 import MP3
            from mutagen.wave import WAVE
            cls = MP3 if s == ".mp3" else WAVE
            f = cls(str(tmp))
            if f.tags is None:
                f.add_tags()
            f.tags.delall("APIC")
            f.tags.add(_id3.APIC(encoding=3, mime=mime, type=3, desc="Cover (front)", data=data))
            f.save()
        elif s in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4, MP4Cover
            fmt = MP4Cover.FORMAT_PNG if "png" in mime.lower() else MP4Cover.FORMAT_JPEG
            f = MP4(str(tmp))
            if f.tags is None:
                f.add_tags()
            f.tags["covr"] = [MP4Cover(data, imageformat=fmt)]
            f.save()
