"""Path template rendering and sanitization for FileMapper."""

from __future__ import annotations

import re
import string
from pathlib import Path, PurePosixPath

from filemapper.models import SourceFile, SourceItem

_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MULTI_SPACE_RE = re.compile(r"\s{2,}")
_EMPTY_PARENS_RE = re.compile(r"\(\s*\)|\[\s*\]")


def sanitize_segment(value: str) -> str:
    """Sanitize a single path segment while preserving readability."""
    cleaned = _ILLEGAL_CHARS_RE.sub("_", value)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip(" .")
    return cleaned


def sanitize_relative_path(rel_path: str) -> str:
    """Sanitize each component of a relative POSIX path."""
    parts = [sanitize_segment(p) for p in PurePosixPath(rel_path).parts if p not in ("", ".", "..")]
    return "/".join(p for p in parts if p)


# A trailing "(Disc 01)" / "Disk 1" marker, or a bare "CD1" / "Part 01" segment.
# "Part 01 - A Subtitle" segments are also part dividers (Sherlock Holmes
# pattern), so the part regex captures an optional "- subtitle" suffix.
_DISC_TRAILING_RE = re.compile(r"(?:^|\s)\(?(?:Disc|Disk)\s*(\d{1,3})\)?\s*$", re.IGNORECASE)
_CD_SEGMENT_RE = re.compile(r"^CD\s*(\d{1,3})$", re.IGNORECASE)
_PART_SEGMENT_RE = re.compile(r"^Part\s*(\d{1,3})(?:\s*-\s*(.+))?$", re.IGNORECASE)


def _flatten_disc_segments(rel_posix: str) -> str:
    """Collapse disc subfolders into filename prefixes.

    Multi-disc releases arrive as ``... (Disc 01)/Track 01.mp3`` etc. Left as
    subfolders, players like Audiobookshelf scan each disc folder as a separate
    book when the book folder holds only subfolders. Flattening the disc marker
    into the filename (``Disc 01 - Track 01.mp3``; likewise bare ``Part 01``
    segments become ``Part 01 - ...``) keeps one item while preserving
    disc/track order. Non-disc subfolders are untouched.
    """
    parts = [p for p in rel_posix.split("/") if p]
    if len(parts) < 2:
        return rel_posix
    prefixes: list[str] = []
    kept: list[str] = []
    for seg in parts[:-1]:
        part_m = _PART_SEGMENT_RE.match(seg)
        m = _DISC_TRAILING_RE.search(seg) or _CD_SEGMENT_RE.match(seg)
        if part_m:
            prefix = f"Part {int(part_m.group(1)):02d}"
            if part_m.group(2):
                prefix += f" - {part_m.group(2).strip()}"
            prefixes.append(prefix)
        elif m:
            prefixes.append(f"Disc {int(m.group(1)):02d}")
        else:
            kept.append(seg)
    if not prefixes:
        return rel_posix
    filename = " - ".join(prefixes + [parts[-1]])
    return "/".join(kept + [filename])


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return ""


def render_target_path(template: str, item: SourceItem, source_file: SourceFile) -> str:
    """Render a target relative POSIX path from a template, item metadata, and file."""
    item_rel = Path(source_file.item_relative_path)
    context: dict[str, str] = {
        "ItemName": sanitize_segment(item.name),
        "ItemRelativePath": _flatten_disc_segments(sanitize_relative_path(source_file.item_relative_path)),
        "Filename": sanitize_segment(item_rel.name),
        "Stem": sanitize_segment(item_rel.stem),
        "Ext": item_rel.suffix.lstrip("."),
    }

    for key, val in item.get_metadata().items():
        if val is not None:
            context[key] = sanitize_segment(str(val))

    formatter = string.Formatter()
    raw = formatter.vformat(template, (), _SafeDict(context))

    # Clean up empty brackets/parens and collapse empty segments
    raw = _EMPTY_PARENS_RE.sub("", raw)
    segments: list[str] = []
    for seg in raw.replace("\\", "/").split("/"):
        cleaned = seg.strip()
        # Strip dangling leading/trailing dashes left by missing optional fields
        cleaned = re.sub(r"^\s*-\s+|\s+-\s*$", "", cleaned).strip(" .")
        if cleaned in ("", ".", ".."):
            continue
        segments.append(cleaned)

    if not segments:
        raise ValueError(f"Template '{template}' produced an empty path for {source_file.relative_path}")

    return "/".join(segments)
