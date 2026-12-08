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
from xml.parsers import expat

_TTML_NS = "http://www.w3.org/ns/ttml"
_TTM_NS = "http://www.w3.org/ns/ttml#metadata"
_TTML_CLOCK_RE = re.compile(
    r"^([0-9]{2,}):([0-5][0-9]):([0-5][0-9])\.([0-9]{3})$"
)
# shortcut: leave TTML over 8 MiB unchanged; raise the cap if legitimate library files need it.
_TTML_REPAIR_MAX_BYTES = 8 * 1024 * 1024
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


def _ttml_clock_ms(value: str | None) -> int | None:
    if not isinstance(value, str):
        return None
    match = _TTML_CLOCK_RE.fullmatch(value)
    if not match:
        return None
    hours, minutes, seconds, millis = (int(part) for part in match.groups())
    return ((hours * 60 + minutes) * 60 + seconds) * 1_000 + millis


class _TtmlRepairRejected(Exception):
    pass


def _attribute_value_span(
    source: str, tag_start: int, wanted: str
) -> tuple[int, int] | None:
    """Locate one attribute value in a parser-validated start tag."""
    if tag_start < 0 or tag_start >= len(source) or source[tag_start] != "<":
        return None
    index = tag_start + 1
    while index < len(source) and source[index] not in " \t\r\n/>":
        index += 1
    while index < len(source):
        while index < len(source) and source[index] in " \t\r\n":
            index += 1
        if index >= len(source) or source[index] in "/>":
            return None
        name_start = index
        while index < len(source) and source[index] not in " \t\r\n=/>":
            index += 1
        name = source[name_start:index]
        while index < len(source) and source[index] in " \t\r\n":
            index += 1
        if index >= len(source) or source[index] != "=":
            return None
        index += 1
        while index < len(source) and source[index] in " \t\r\n":
            index += 1
        if index >= len(source) or source[index] not in "\"'":
            return None
        quote = source[index]
        value_start = index + 1
        value_end = source.find(quote, value_start)
        if value_end < 0:
            return None
        if name == wanted:
            return value_start, value_end
        index = value_end + 1
    return None


def repair_ttml_paragraph_starts(ttml: str) -> str:
    """Repair only the strongly fingerprinted word-timing paragraph offset bug."""
    if not isinstance(ttml, str):
        return ttml
    try:
        if len(ttml.encode("utf-8")) > _TTML_REPAIR_MAX_BYTES:
            return ttml
    except UnicodeEncodeError:
        return ttml
    source_scan_char = 0
    source_scan_byte = 0

    def source_char_index(parser_byte_index: int) -> int:
        nonlocal source_scan_char, source_scan_byte
        if parser_byte_index < source_scan_byte:
            raise _TtmlRepairRejected
        while source_scan_byte < parser_byte_index:
            if source_scan_char >= len(ttml):
                raise _TtmlRepairRejected
            source_scan_byte += len(ttml[source_scan_char].encode("utf-8"))
            source_scan_char += 1
        if source_scan_byte != parser_byte_index:
            raise _TtmlRepairRejected
        return source_scan_char

    stack: list[dict[str, Any]] = []
    paragraphs: list[dict[str, Any]] = []
    body_count = 0
    ttml_paragraph_count = 0
    node_count = 0
    root_name: tuple[str, str] | None = None
    parser = expat.ParserCreate(namespace_separator="}")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def reject_doctype(*_args) -> None:
        raise _TtmlRepairRejected

    def start_element(name: str, attrs: dict[str, str]) -> None:
        nonlocal body_count, node_count, root_name, ttml_paragraph_count
        node_count += 1
        if node_count > 100_000 or len(stack) >= 128:
            raise _TtmlRepairRejected
        namespace, local_name = name.rsplit("}", 1) if "}" in name else ("", name)
        if not stack:
            root_name = (namespace, local_name)
        if local_name == "seq" or attrs.get("timeContainer") not in (None, "par"):
            raise _TtmlRepairRejected
        if "dur" in attrs:
            raise _TtmlRepairRejected
        for key in ("begin", "end"):
            if key in attrs and _ttml_clock_ms(attrs[key]) is None:
                raise _TtmlRepairRejected
        if local_name in {"tt", "body", "div"} and (
            "begin" in attrs or "end" in attrs
        ):
            raise _TtmlRepairRejected
        if local_name == "body" and namespace == _TTML_NS:
            body_count += 1
            if body_count > 1:
                raise _TtmlRepairRejected
        if local_name == "p" and namespace == _TTML_NS:
            ttml_paragraph_count += 1

        parent = stack[-1] if stack else None
        active_paragraph = parent["active_paragraph"] if parent else None
        if active_paragraph is not None:
            direct_child = parent.get("paragraph") is active_paragraph
            if direct_child and local_name == "span" and namespace == _TTML_NS:
                has_timing = "begin" in attrs or "end" in attrs
                span = {
                    "timed": has_timing,
                    "offset": active_paragraph["char_count"],
                    "start": _ttml_clock_ms(attrs.get("begin")),
                    "end": _ttml_clock_ms(attrs.get("end")),
                }
                active_paragraph["spans"].append(span)
                if has_timing:
                    active_paragraph["has_timed_span"] = True
                    if span["start"] is None or span["end"] is None:
                        active_paragraph["invalid_span"] = True
            else:
                active_paragraph["nonflat"] = True
                if local_name == "span" and ("begin" in attrs or "end" in attrs):
                    active_paragraph["has_timed_span"] = True
                    active_paragraph["nested_timed_span"] = True

        is_target_paragraph = (
            local_name == "p"
            and namespace == _TTML_NS
            and len(stack) == 3
            and stack[0]["name"] == (_TTML_NS, "tt")
            and stack[1]["name"] == (_TTML_NS, "body")
            and stack[2]["name"] == (_TTML_NS, "div")
        )
        paragraph = None
        if is_target_paragraph:
            if "begin" not in attrs or "end" not in attrs:
                raise _TtmlRepairRejected
            paragraph = {
                "attrs": attrs,
                "char_count": 0,
                "spans": [],
                "has_timed_span": False,
                "invalid_span": False,
                "nested_timed_span": False,
                "nonflat": False,
                "source_start": source_char_index(parser.CurrentByteIndex),
            }
            paragraphs.append(paragraph)
        frame = {
            "name": (namespace, local_name),
            "attrs": attrs,
            "paragraph": paragraph,
            "active_paragraph": paragraph or active_paragraph,
        }
        stack.append(frame)

    def end_element(_name: str) -> None:
        if not stack:
            raise _TtmlRepairRejected
        stack.pop()

    def character_data(data: str) -> None:
        if stack and stack[-1]["active_paragraph"] is not None:
            stack[-1]["active_paragraph"]["char_count"] += len(data)

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.CharacterDataHandler = character_data
    parser.StartDoctypeDeclHandler = reject_doctype

    try:
        parser.Parse(ttml, True)
    except (_TtmlRepairRejected, expat.ExpatError, ValueError, TypeError):
        return ttml

    if (
        root_name != (_TTML_NS, "tt")
        or body_count != 1
        or ttml_paragraph_count != len(paragraphs)
    ):
        return ttml

    word_paragraphs = []
    broad_matches = []
    strong_matches = []
    for paragraph in paragraphs:
        if not paragraph["has_timed_span"]:
            if paragraph["spans"] or paragraph["nonflat"]:
                return ttml
            continue
        spans = paragraph["spans"]
        if (
            paragraph["nonflat"]
            or paragraph["nested_timed_span"]
            or paragraph["invalid_span"]
            or not spans
            or any(not span["timed"] for span in spans)
            or any(span["end"] <= span["start"] for span in spans)
        ):
            return ttml
        word_paragraphs.append(paragraph)
        start = _ttml_clock_ms(paragraph["attrs"].get("begin"))
        end = _ttml_clock_ms(paragraph["attrs"].get("end"))
        if start is None or end is None:
            continue
        earliest = min(span["start"] for span in spans)
        latest_end = max(span["end"] for span in spans)
        if (
            start <= 100
            and start == spans[-1]["offset"]
            and end == latest_end
        ):
            begin_span = _attribute_value_span(
                ttml, paragraph["source_start"], "begin"
            )
            if begin_span is None or ttml[slice(*begin_span)] != paragraph["attrs"]["begin"]:
                continue
            paragraph["begin_span"] = begin_span
            paragraph["repair_start"] = earliest
            broad_matches.append(paragraph)
            if earliest - start >= 1_000:
                strong_matches.append(paragraph)

    if len(strong_matches) < 3 or len(strong_matches) * 2 <= len(word_paragraphs):
        return ttml

    replacements = []
    for paragraph in broad_matches:
        begin = paragraph["repair_start"]
        end = _ttml_clock_ms(paragraph["attrs"].get("end"))
        if begin < end:
            replacements.append((paragraph["begin_span"], _ttml_time(begin)))
    if not replacements:
        return ttml
    parts = []
    cursor = 0
    for (start, end), value in replacements:
        parts.extend((ttml[cursor:start], value))
        cursor = end
    parts.append(ttml[cursor:])
    return "".join(parts)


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


def ttml_has_valid_native_timing(ttml: str | None) -> bool:
    """True only when every non-empty paragraph has valid timed spans."""
    if not ttml:
        return False
    try:
        root = ET.fromstring(ttml)
    except (ET.ParseError, ValueError):
        return False
    if root.tag != f"{{{_TTML_NS}}}tt":
        return False

    paragraphs = [
        node for node in root.iter()
        if node.tag.rsplit("}", 1)[-1] == "p"
        and "".join(node.itertext()).strip()
    ]
    if not paragraphs:
        return False
    found_span = False
    for paragraph in paragraphs:
        spans = [
            node for node in paragraph.iter()
            if node is not paragraph and node.tag.rsplit("}", 1)[-1] == "span"
        ]
        if not spans:
            return False
        for span in spans:
            if any(
                child.tag.rsplit("}", 1)[-1] == "span"
                for child in span.iter()
                if child is not span
            ):
                return False
            try:
                start = _parse_ttml_time(span.attrib.get("begin"))
                end = _parse_ttml_time(span.attrib.get("end"))
            except (ValueError, OverflowError):
                return False
            if (
                start is None
                or end is None
                or end <= start
                or not "".join(span.itertext()).strip()
            ):
                return False
            found_span = True
    return found_span


def ttml_has_valid_line_timing(ttml: str | None) -> bool:
    """True only for complete, paragraph-timed TTML with no timed spans."""
    if not ttml:
        return False
    try:
        root = ET.fromstring(ttml)
    except (ET.ParseError, ValueError):
        return False
    if root.tag != f"{{{_TTML_NS}}}tt":
        return False
    if any(
        node.tag.rsplit("}", 1)[-1] == "span"
        and ("begin" in node.attrib or "end" in node.attrib)
        for node in root.iter()
    ):
        return False

    paragraphs = [
        node for node in root.iter()
        if node.tag.rsplit("}", 1)[-1] == "p"
        and "".join(node.itertext()).strip()
    ]
    if not paragraphs:
        return False
    for paragraph in paragraphs:
        try:
            start = _parse_ttml_time(paragraph.attrib.get("begin"))
            end = _parse_ttml_time(paragraph.attrib.get("end"))
        except (ValueError, OverflowError):
            return False
        if start is None or end is None or end <= start:
            return False
    return True


def timed_lines_to_ttml(lines: list[dict[str, Any]], *, word_timing: bool) -> str | None:
    """Render LiriQo timed lines into TTML without changing upstream timing."""
    rendered: list[str] = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        text = line.get("text")
        line_start = _valid_ms(line.get("start"))
        end = _valid_ms(line.get("end"))
        if not isinstance(text, str) or not text.strip() or line_start is None or end is None:
            continue
        if end <= line_start:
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
                    match_index = source.find(word_text, cursor)
                    if match_index < 0:
                        aligned = False
                        break
                    content_parts.append(escape(source[cursor:match_index]))
                    content_parts.append(span)
                    cursor = match_index + len(word_text)
                if aligned:
                    content_parts.append(escape(source[cursor:]))
                else:
                    content_parts = []
                if aligned:
                    content = "".join(content_parts)
        rendered.append(
            f'<p begin="{_ttml_time(line_start)}" end="{_ttml_time(end)}">{content}</p>'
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
