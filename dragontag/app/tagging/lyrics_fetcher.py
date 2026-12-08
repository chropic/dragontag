"""Lyrics lookup and conversion.

LiriQo is queried in its fast quality mode first, which exposes Apple Music's
native word/character timings when available. The slower all-provider request
is only made when that result misses the enabled quality tiers. Timings are
kept in TTML as well as readable plain lyrics. LRCLIB Enhanced LRC is retained
as a line-synced fallback where possible; network misses never fail ingest.
"""
from __future__ import annotations

import logging
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from ..config import settings
from .lyrics_format import (
    repair_ttml_paragraph_starts,
    timed_lines_to_ttml,
    ttml_has_valid_native_timing,
    ttml_timing_level,
    ttml_to_line_ttml,
    ttml_to_plain_text,
)

log = logging.getLogger(__name__)

_LIRIQO_BASE = "https://api.liriqo-alfarrizi.my.id/v1"
_LRCLIB_BASE = "https://lrclib.net/api"
_HEADERS = {"User-Agent": "dragontag/0.1 (https://github.com/chropic/dragontag)"}
_MAX_BYTES = 8 * 1024 * 1024
_LRC_TS = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")
_LRC_META = re.compile(
    r"^\[(?:ar|ti|al|by|offset|re|ve|length|la|au|id|kana):[^\]]*\]$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LyricsResult:
    """A lyric payload with independent human-readable and timed forms."""

    text: str
    provider: str
    sync_level: str
    ttml: str | None = None
    synced_text: str | None = None


def fetch_result(
    artist: str | None,
    title: str | None,
    album: str | None = None,
    duration: float | None = None,
    *,
    native_only: bool = False,
) -> LyricsResult | None:
    """Return the best enabled lyric tier, preferring LiriQo's Apple Music data.

    When the primary result is unsuitable, ``lyrics_fallback_providers`` is
    honored in user-selected order using the API's full provider response.
    """
    if not artist or not title:
        return None

    cfg = settings()
    if native_only and not cfg.lyrics_fetch_native:
        return None
    if not (cfg.lyrics_fetch_native or cfg.lyrics_fetch_synced or cfg.lyrics_fetch_unsynced):
        return None
    query = _query_params(artist, title, album, duration)
    data = None
    primary_result: LyricsResult | None = None
    try:
        data = _request_json(f"{_LIRIQO_BASE}/lyrics", query)
    except Exception as exc:
        log.debug("LiriQo lyrics lookup failed for %r / %r: %s", artist, title, exc)

    if isinstance(data, dict):
        primary = data.get("primary")
        if isinstance(primary, dict) and _candidate_matches(
            primary, artist, title, duration, data.get("metadata")
        ):
            primary_result = _candidate_result(
                primary,
                cfg,
                video_id=data.get("videoId"),
                allow_raw_ttml=True,
                native_only=native_only,
            )
            if primary_result and (
                native_only
                or _lyrics_result_rank(primary_result) >= _preferred_tier_rank(cfg)
            ):
                return primary_result

    providers = list(cfg.lyrics_fallback_providers)
    if not providers:
        return primary_result if isinstance(data, dict) else None

    full = None
    if isinstance(data, dict):
        try:
            full = _request_json(f"{_LIRIQO_BASE}/lyrics", {**query, "full": 1})
        except Exception as exc:
            log.debug("LiriQo fallback lookup failed for %r / %r: %s", artist, title, exc)

    tracks = full.get("tracks") if isinstance(full, dict) else None
    by_provider = {
        row.get("provider"): row
        for row in tracks or []
        if isinstance(row, dict) and isinstance(row.get("provider"), str)
    }
    for provider in providers:
        candidate = by_provider.get(provider)
        if candidate is None or not _candidate_matches(
            candidate, artist, title, duration,
            full.get("metadata") if isinstance(full, dict) else None,
        ):
            continue
        result = _candidate_result(candidate, cfg, native_only=native_only)
        if result is not None and (
            native_only
            or _lyrics_result_rank(result) >= _lyrics_result_rank(primary_result)
        ):
            return result

    # Preserve the original direct LRCLIB path as a resilience fallback when
    # its normalized LiriQo result is missing or unusable.
    if not native_only and "lrclib" in providers:
        try:
            result = _fetch_lrclib(artist, title, album, duration, cfg)
            if result is not None and _lyrics_result_rank(result) >= _lyrics_result_rank(
                primary_result
            ):
                return result
        except Exception as exc:
            log.debug("LRCLIB lyrics lookup failed for %r / %r: %s", artist, title, exc)
    return None if native_only else (
        primary_result if isinstance(data, dict) else None
    )


def fetch(
    artist: str | None,
    title: str | None,
    album: str | None = None,
    duration: float | None = None,
) -> str | None:
    """Compatibility wrapper returning readable lyrics, or ``None`` on a miss."""
    result = fetch_result(artist, title, album, duration)
    return result.text if result else None


def _query_params(artist, title, album, duration) -> dict[str, Any]:
    params: dict[str, Any] = {"title": title, "artist": artist}
    if album:
        params["album"] = album
    if duration is not None:
        params["duration"] = max(1, int(duration))
    return params


def _preferred_tier_rank(cfg) -> int:
    if cfg.lyrics_fetch_native:
        return 2
    if cfg.lyrics_fetch_synced:
        return 1
    return 0


def _lyrics_result_rank(result: LyricsResult | None) -> int:
    if result is None:
        return -1
    if result.sync_level in {"word", "character", "syllable"}:
        return 2
    if result.sync_level == "line":
        return 1
    return 0


def _request_json(url: str, params: dict[str, Any]) -> Any:
    import json

    from ..net import fetch_bytes

    response, body = fetch_bytes(
        url,
        params=params,
        headers=_HEADERS,
        timeout=settings().network_timeout_seconds,
        max_bytes=_MAX_BYTES,
        validate=False,
        allow_redirects=False,
    )
    if response.status_code != 200:
        return None
    return json.loads(body)


def _candidate_matches(
    candidate: dict,
    artist: str,
    title: str,
    duration: float | None,
    metadata: Any = None,
) -> bool:
    """Reject title/artist near-misses and obviously different versions."""
    metadata = metadata if isinstance(metadata, dict) else {}
    got_title = candidate.get("title") or candidate.get("trackName") or metadata.get("title")
    got_artist = candidate.get("artist") or candidate.get("artistName") or metadata.get("artist")
    if _norm(got_title) != _norm(title) or _norm(got_artist) != _norm(artist):
        return False
    if duration is not None:
        got_duration = candidate.get("duration") or metadata.get("duration")
        try:
            remote_duration = float(got_duration)
        except (TypeError, ValueError):
            remote_duration = None
        if remote_duration is not None and abs(remote_duration - duration) > max(8, duration * 0.04):
            return False
    return True


def _candidate_result(
    candidate: dict,
    cfg,
    *,
    video_id: Any = None,
    allow_raw_ttml: bool = False,
    native_only: bool = False,
) -> LyricsResult | None:
    if candidate.get("instrumental") or candidate.get("isInstrumental"):
        return None
    plain = candidate.get("plain")
    if not isinstance(plain, str) or not plain.strip():
        plain = candidate.get("plainLyrics") or ""
    if not isinstance(plain, str) or not plain.strip():
        plain = ""
    timed = candidate.get("timed")
    if not isinstance(timed, list):
        timed = []
    top_words = candidate.get("words")
    if isinstance(top_words, list):
        timed = [
            ({**line, "words": top_words[index]}
             if isinstance(line, dict) and not line.get("words")
             and index < len(top_words) and isinstance(top_words[index], list)
             else line)
            for index, line in enumerate(timed)
        ]
    sync_level = str(candidate.get("syncLevel") or "").lower()
    synced_lrc = candidate.get("syncedLyrics")
    has_lrc_timing = isinstance(synced_lrc, str) and bool(_LRC_TS.search(synced_lrc))
    raw_ttml = candidate.get("ttml")
    if not isinstance(raw_ttml, str) or "<tt" not in raw_ttml[:500].lower():
        raw_ttml = None
    if raw_ttml:
        raw_ttml = repair_ttml_paragraph_starts(raw_ttml)
    raw_level = ttml_timing_level(raw_ttml) if raw_ttml else None

    # The optional endpoint returns upstream Apple Music TTML. Prefer it when
    # it actually carries native spans; a line-only document must not replace
    # richer word timings already present in the JSON response.
    if allow_raw_ttml and cfg.lyrics_fetch_native and raw_level != "word":
        fetched_ttml = _fetch_raw_ttml(video_id)
        if fetched_ttml:
            fetched_level = ttml_timing_level(fetched_ttml)
            if fetched_level == "word" or raw_level is None:
                raw_ttml = fetched_ttml
                raw_level = fetched_level

    has_word_timing = any(
        isinstance(line, dict)
        and isinstance(line.get("words"), list)
        and any(
            isinstance(word, dict)
            and isinstance(word.get("text"), str)
            and word.get("start") is not None
            and word.get("end") is not None
            for word in line["words"]
        )
        for line in timed
    )
    has_word_timing = has_word_timing and (
        sync_level in {"word", "character", "syllable"} or bool(top_words)
    )
    if not plain and has_lrc_timing:
        plain = _lrc_plain(synced_lrc)
    if not plain and isinstance(raw_ttml, str):
        plain = ttml_to_plain_text(raw_ttml)
    if not plain and timed:
        plain = "\n".join(
            line["text"].strip()
            for line in timed
            if isinstance(line, dict) and isinstance(line.get("text"), str) and line["text"].strip()
        )
    if not plain.strip():
        return None
    provider = str(candidate.get("provider") or "unknown")

    if native_only:
        raw_native_claim = sync_level in {"word", "character", "syllable"}
        if (
            raw_ttml
            and raw_level == "word"
            and ttml_has_valid_native_timing(raw_ttml)
            and (
                raw_native_claim
                or (not sync_level and _raw_ttml_has_multiple_spans(raw_ttml))
            )
        ):
            ttml_text = ttml_to_plain_text(raw_ttml)
            if _norm(ttml_text) == _norm(plain):
                native_level = (
                    sync_level
                    if sync_level in {"word", "character", "syllable"}
                    else "word"
                )
                return LyricsResult(plain.strip(), provider, native_level, raw_ttml)
        structured_native_claim = raw_native_claim or (
            not sync_level and bool(top_words)
        )
        if (
            has_word_timing
            and structured_native_claim
            and _native_timed_lines_are_valid(timed)
        ):
            timed_text = "\n".join(line["text"].strip() for line in timed)
            if _norm(timed_text) == _norm(plain):
                ttml = timed_lines_to_ttml(timed, word_timing=True)
                if ttml and ttml_has_valid_native_timing(ttml):
                    native_level = (
                        sync_level
                        if sync_level in {"word", "character", "syllable"}
                        else "word"
                    )
                    return LyricsResult(plain.strip(), provider, native_level, ttml)
        return None

    has_line_timing = (
        has_word_timing
        or raw_level in {"word", "line"}
        or sync_level == "line"
        or has_lrc_timing
        or any(
            isinstance(line, dict) and line.get("start") is not None
            for line in timed
        )
    )
    if raw_level == "word" and cfg.lyrics_fetch_native:
        native_level = (
            sync_level if sync_level in {"word", "character", "syllable"} else "word"
        )
        return LyricsResult(plain.strip(), provider, native_level, raw_ttml)

    if has_word_timing and cfg.lyrics_fetch_native:
        ttml = timed_lines_to_ttml(timed, word_timing=True)
        if ttml and ttml_timing_level(ttml) == "word":
            return LyricsResult(plain.strip(), provider, sync_level or "word", ttml)
    if raw_level == "line" and cfg.lyrics_fetch_synced:
        return LyricsResult(plain.strip(), provider, "line", raw_ttml)
    if has_line_timing and cfg.lyrics_fetch_synced:
        ttml = timed_lines_to_ttml(timed, word_timing=False)
        if not ttml and raw_ttml:
            ttml = ttml_to_line_ttml(raw_ttml)
        if not ttml and has_lrc_timing:
            ttml = _lrc_to_ttml(synced_lrc)
        if ttml:
            return LyricsResult(plain.strip(), provider, "line", ttml)
    if cfg.lyrics_fetch_unsynced:
        return LyricsResult(plain.strip(), provider, "plain")
    return None


def _native_timed_lines_are_valid(lines: list) -> bool:
    """Reject partial or malformed structured timings before an upgrade."""
    if not lines:
        return False
    for line in lines:
        if not isinstance(line, dict):
            return False
        text = line.get("text")
        start = _finite_ms(line.get("start"))
        end = _finite_ms(line.get("end"))
        words = line.get("words")
        if (
            not isinstance(text, str)
            or not text.strip()
            or start is None
            or end is None
            or end <= start
            or not isinstance(words, list)
            or not words
        ):
            return False
        for word in words:
            if not isinstance(word, dict):
                return False
            word_text = word.get("text")
            word_start = _finite_ms(word.get("start"))
            word_end = _finite_ms(word.get("end"))
            if (
                not isinstance(word_text, str)
                or not word_text
                or word_start is None
                or word_end is None
                or word_end <= word_start
            ):
                return False
    return True


def _raw_ttml_has_multiple_spans(ttml: str) -> bool:
    try:
        root = ET.fromstring(ttml)
    except (ET.ParseError, ValueError):
        return False
    return any(
        sum(
            child.tag.rsplit("}", 1)[-1] == "span"
            for child in paragraph.iter()
            if child is not paragraph
        ) > 1
        for paragraph in root.iter()
        if paragraph.tag.rsplit("}", 1)[-1] == "p"
    )


def _finite_ms(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _fetch_raw_ttml(video_id: Any) -> str | None:
    if not isinstance(video_id, str) or not video_id.strip():
        return None
    from ..net import fetch_bytes

    try:
        response, body = fetch_bytes(
            f"{_LIRIQO_BASE}/ttml",
            params={"v": video_id},
            headers=_HEADERS,
            timeout=settings().network_timeout_seconds,
            max_bytes=_MAX_BYTES,
            validate=False,
            allow_redirects=False,
        )
        if response.status_code == 200:
            text = body.decode("utf-8", errors="replace").strip()
            if text.startswith("<?xml") or "<tt" in text[:500]:
                return repair_ttml_paragraph_starts(text)
    except Exception as exc:
        log.debug("LiriQo raw TTML lookup failed: %s", exc)
    return None


def _fetch_lrclib(
    artist: str,
    title: str,
    album: str | None,
    duration: float | None,
    cfg,
) -> LyricsResult | None:
    import json

    from ..net import fetch_bytes

    params: dict[str, Any] = {"track_name": title, "artist_name": artist}
    if album:
        params["album_name"] = album
    if duration is not None:
        params["duration"] = int(duration)
    response, body = fetch_bytes(
        f"{_LRCLIB_BASE}/get", params=params, headers=_HEADERS,
        timeout=cfg.network_timeout_seconds, max_bytes=_MAX_BYTES, validate=False,
        allow_redirects=True,
    )
    if response.status_code == 200:
        result = _lrclib_result(json.loads(body))
        if result is not None:
            return result

    response, body = fetch_bytes(
        f"{_LRCLIB_BASE}/search",
        params={"track_name": title, "artist_name": artist},
        headers=_HEADERS,
        timeout=cfg.network_timeout_seconds,
        max_bytes=_MAX_BYTES,
        validate=False,
        allow_redirects=True,
    )
    if response.status_code == 200:
        hits = json.loads(body)
        if isinstance(hits, list):
            for hit in hits:
                if not isinstance(hit, dict) or not _hit_matches(hit, artist, title):
                    continue
                if not _candidate_matches(hit, artist, title, duration):
                    continue
                result = _lrclib_result(hit)
                if result is not None:
                    return result
    return None


def _lrclib_result(data: dict) -> LyricsResult | None:
    if data.get("instrumental"):
        return None
    synced = data.get("syncedLyrics")
    if isinstance(synced, str) and synced.strip():
        plain = _lrc_plain(synced)
        ttml = _lrc_to_ttml(synced)
        if ttml and settings().lyrics_fetch_synced:
            return LyricsResult(
                plain,
                "lrclib",
                "line",
                ttml,
                synced,
            )
    plain = data.get("plainLyrics")
    if not isinstance(plain, str) or not plain.strip():
        plain = _lrc_plain(synced) if isinstance(synced, str) else ""
    if plain and plain.strip() and settings().lyrics_fetch_unsynced:
        return LyricsResult(plain.strip(), "lrclib", "plain")
    return None


def _lrc_plain(text: str) -> str:
    return "\n".join(
        line.strip()
        for line in (_LRC_TS.sub("", row).strip() for row in text.splitlines())
        if line and not _LRC_META.fullmatch(line)
    )


def _lrc_to_ttml(text: str) -> str | None:
    timed: list[tuple[int, str]] = []
    for row in text.splitlines():
        matches = list(_LRC_TS.finditer(row))
        lyric = _LRC_TS.sub("", row).strip()
        if not lyric:
            continue
        for match in matches:
            fraction = (match.group(3) or "").ljust(3, "0")[:3]
            millis = (int(match.group(1)) * 60 + int(match.group(2))) * 1_000
            millis += int(fraction or "0")
            timed.append((millis, lyric))
    timed.sort(key=lambda item: item[0])
    lines = []
    for index, (start, text) in enumerate(timed):
        next_start = timed[index + 1][0] if index + 1 < len(timed) else start + 5_000
        lines.append({"text": text, "start": start, "end": max(start + 1, next_start)})
    return timed_lines_to_ttml(lines, word_timing=False)


def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _hit_matches(hit: dict, artist: str, title: str) -> bool:
    """True only when a LRCLIB search hit matches the requested credit/title."""
    return _norm(hit.get("trackName")) == _norm(title) and _norm(hit.get("artistName")) == _norm(artist)


def _parse(data: dict) -> str | None:
    """Legacy LRCLIB parser retained for callers that used the old helper."""
    if data.get("instrumental"):
        return None
    return data.get("syncedLyrics") or data.get("plainLyrics") or None
