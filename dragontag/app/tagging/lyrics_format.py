"""Small, format-neutral conversions for timed lyric text.

The tag writers keep a plain lyric value for compatibility and a TTML value
for clients that understand word/character timing. ID3 additionally maps those
timed spans to its native SYLT frame.
"""
from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from html import escape
from typing import Any

_TTML_NS = "http://www.w3.org/ns/ttml"
_TTM_NS = "http://www.w3.org/ns/ttml#metadata"
_TIME_RE = re.compile(
    r"^(?:(\d+):)?(\d{1,2}):(\d{2})(?:\.(\d+))?$|^(\d+(?:\.\d+)?)(ms|s)$"
)


def _valid_ms(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return round(number)


def _ttml_time(milliseconds: int) -> str:
    hours, rem = divmod(milliseconds, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def ttml_timing_level(ttml: str | None) -> str | None:
    """Classify timed TTML as word-level or line-level, rejecting untimed XML."""
    if not ttml:
        return None
    try:
        root = ET.fromstring(ttml)
    except (ET.ParseError, ValueError):
        return None
    has_line_timing = False
    for node in root.iter():
        name = node.tag.rsplit("}", 1)[-1]
        if not node.attrib.get("begin") or not "".join(node.itertext()).strip():
            continue
        if name == "span":
            return "word"
        if name == "p":
            has_line_timing = True
    return "line" if has_line_timing else None


def timed_lines_to_ttml(lines: list[dict[str, Any]], *, word_timing: bool) -> str | None:
    """Render LiriQo timed lines into TTML without changing upstream timing."""
    rendered: list[str] = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        text = line.get("text")
        start = _valid_ms(line.get("start"))
        end = _valid_ms(line.get("end"))
        if not isinstance(text, str) or not text.strip() or start is None or end is None:
            continue
        if end <= start:
            continue
        content = escape(text.strip())
        words = line.get("words")
        if word_timing and isinstance(words, list):
            spans: list[tuple[str, str]] = []
            for word in words:
                if not isinstance(word, dict):
                    continue
                word_text = word.get("text")
                word_start = _valid_ms(word.get("start"))
                word_end = _valid_ms(word.get("end"))
                if (
                    not isinstance(word_text, str)
                    or not word_text
                    or word_start is None
                    or word_end is None
                    or word_end <= word_start
                ):
                    continue
                spans.append((
                    word_text,
                    f'<span begin="{_ttml_time(word_start)}" '
                    f'end="{_ttml_time(word_end)}">{escape(word_text)}</span>',
                ))
            if spans:
                # Align every timed token against the source line. This keeps
                # native character/syllable fragments contiguous, inserts the
                # original spaces between words, and retains punctuation or
                # untimed material between spans without guessing boundaries.
                source = text.strip()
                cursor = 0
                content_parts = []
                aligned = True
                for word_text, span in spans:
                    start = source.find(word_text, cursor)
                    if start < 0:
                        aligned = False
                        break
                    content_parts.append(escape(source[cursor:start]))
                    content_parts.append(span)
                    cursor = start + len(word_text)
                if aligned:
                    content_parts.append(escape(source[cursor:]))
                else:
                    content_parts = []
                if aligned:
                    content = "".join(content_parts)
        rendered.append(
            f'<p begin="{_ttml_time(start)}" end="{_ttml_time(end)}">{content}</p>'
        )
    if not rendered:
        return None
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<tt xmlns="{_TTML_NS}" xmlns:ttm="{_TTM_NS}" xml:lang="und">'
        "<head><metadata><ttm:title>Lyrics</ttm:title></metadata></head>"
        f"<body><div>{''.join(rendered)}</div></body></tt>"
    )


def timed_items_to_ttml(items: list[tuple[str, int]]) -> str | None:
    """Convert ID3 SYLT start-time pairs into TTML with inferred end times."""
    clean = [
        (text.strip(), start)
        for text, raw_start in items
        if isinstance(text, str) and text.strip()
        and (start := _valid_ms(raw_start)) is not None
    ]
    if not clean:
        return None
    lines = []
    for index, (text, start) in enumerate(clean):
        next_start = clean[index + 1][1] if index + 1 < len(clean) else start + 1_000
        end = max(start + 1, next_start)
        lines.append({
            "text": text,
            "start": start,
            "end": end,
            "words": [{"text": text, "start": start, "end": end}],
        })
    return timed_lines_to_ttml(lines, word_timing=True)


def ttml_to_plain_text(ttml: str) -> str:
    """Extract readable lyrics from a TTML document, or return empty on bad XML."""
    try:
        root = ET.fromstring(ttml)
    except (ET.ParseError, ValueError):
        return ""
    lines = []
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] != "p":
            continue
        text = "".join(node.itertext()).strip()
        if text:
            lines.append(text)
    return "\n".join(lines)


def _parse_ttml_time(value: str | None) -> int | None:
    if not value:
        return None
    match = _TIME_RE.fullmatch(value.strip())
    if not match:
        return None
    if match.group(5) is not None:
        number = float(match.group(5))
        return _valid_ms(number if match.group(6) == "ms" else number * 1_000)
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    fraction = match.group(4) or ""
    fraction_ms = round(float(f"0.{fraction}") * 1_000) if fraction else 0
    return ((hours * 60 + minutes) * 60 + seconds) * 1_000 + fraction_ms


def ttml_to_line_ttml(ttml: str) -> str | None:
    """Downgrade timed TTML to paragraph-level timing without timed spans."""
    try:
        root = ET.fromstring(ttml)
    except (ET.ParseError, ValueError):
        return None

    lines: list[dict[str, Any]] = []
    for paragraph in root.iter():
        if paragraph.tag.rsplit("}", 1)[-1] != "p":
            continue
        text = "".join(paragraph.itertext()).strip()
        start = _parse_ttml_time(paragraph.attrib.get("begin"))
        end = _parse_ttml_time(paragraph.attrib.get("end"))
        if end is None and start is not None:
            duration = _parse_ttml_time(paragraph.attrib.get("dur"))
            if duration is not None:
                end = start + duration
        if text and start is not None:
            lines.append({"text": text, "start": start, "end": end})

    for index, line in enumerate(lines):
        start = line["start"]
        if line["end"] is None or line["end"] <= start:
            next_start = next(
                (
                    later["start"]
                    for later in lines[index + 1:]
                    if later["start"] > start
                ),
                start + 5_000,
            )
            line["end"] = max(start + 1, next_start)
    return timed_lines_to_ttml(lines, word_timing=False)


def ttml_to_id3_items(ttml: str) -> list[tuple[str, int]]:
    """Return timestamped text segments suitable for an ID3 SYLT frame."""
    try:
        root = ET.fromstring(ttml)
    except (ET.ParseError, ValueError):
        return []
    items: list[tuple[str, int]] = []
    for paragraph in root.iter():
        if paragraph.tag.rsplit("}", 1)[-1] != "p":
            continue
        timed_spans = []
        for span in paragraph.iter():
            if span is paragraph or span.tag.rsplit("}", 1)[-1] != "span":
                continue
            start = _parse_ttml_time(span.attrib.get("begin"))
            # A parent span that only groups independently-timed descendants
            # must not duplicate their text in the SYLT frame.
            has_timed_child = any(
                child is not span
                and child.tag.rsplit("}", 1)[-1] == "span"
                and child.attrib.get("begin")
                for child in span.iter()
            )
            text = "".join(span.itertext()).strip()
            if start is not None and text and not has_timed_child:
                timed_spans.append((text, start))
        if timed_spans:
            items.extend(timed_spans)
            continue
        start = _parse_ttml_time(paragraph.attrib.get("begin"))
        text = "".join(paragraph.itertext()).strip()
        if start is not None and text:
            items.append((text, start))
    return sorted(items, key=lambda item: item[1])
