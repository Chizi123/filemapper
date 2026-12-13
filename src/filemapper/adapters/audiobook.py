"""Audiobook metadata adapter using mutagen tags and tracker filename heuristics."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

import mutagen

from filemapper.adapters import AdapterResult

AUDIO_EXTENSIONS = {".m4b", ".m4a", ".mp3", ".flac", ".ogg", ".opus", ".aac", ".wma"}
SIDECAR_IMAGE_NAMES = {"cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "folder.png"}

_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]")
_PAREN_JUNK_RE = re.compile(
    r"\((?:unabridged|abridged|audiobook|m4b|mp3|flac|\d+\s*kbps|eng|english)\)",
    re.IGNORECASE,
)
_SERIES_BRACKET_RE = re.compile(r"\[(?P<series>[^\]]+?)\s+(?P<idx>\d+(?:\.\d+)?)\]")


def _first_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, (list, tuple)):
        if not val:
            return None
        val = val[0]
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="ignore").strip() or None
    text = str(val).strip()
    return text or None


def _extract_year(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    m = _YEAR_RE.search(text)
    return m.group(1) if m else None


def _read_audio_tags(audio_path: Path, is_multi_file: bool) -> dict[str, str]:
    """Read normalized audiobook metadata from an audio file via mutagen."""
    tags_out: dict[str, str] = {}
    try:
        easy = mutagen.File(audio_path, easy=True)
    except Exception:
        easy = None

    if easy is not None and getattr(easy, "tags", None):
        t = easy.tags
        author = _first_str(t.get("albumartist")) or _first_str(t.get("artist"))
        album = _first_str(t.get("album"))
        title = _first_str(t.get("title"))
        year = _extract_year(_first_str(t.get("date")) or _first_str(t.get("originaldate")))
        narrator = _first_str(t.get("composer"))

        if author:
            tags_out["Author"] = author
        # For multi-file MP3s, track 'title' is often 'Chapter 01'; 'album' is the book title.
        book_title = album if (is_multi_file and album) else (album or title)
        if book_title:
            tags_out["Title"] = book_title
        if year:
            tags_out["Year"] = year
        if narrator:
            tags_out["Narrator"] = narrator

    # Check raw tags for MP4/ID3 series tags if not yet found
    try:
        raw = mutagen.File(audio_path, easy=False)
    except Exception:
        raw = None

    if raw is not None and getattr(raw, "tags", None):
        rt = raw.tags
        # MP4 freeform iTunes atoms
        for key in ("----:com.apple.iTunes:SERIES", "----:com.apple.iTunes:series"):
            if key in rt and "Series" not in tags_out:
                val = _first_str(rt[key])
                if val:
                    tags_out["Series"] = val
        for key in ("----:com.apple.iTunes:SERIES-PART", "----:com.apple.iTunes:series-part"):
            if key in rt and "SeriesIndex" not in tags_out:
                val = _first_str(rt[key])
                if val:
                    tags_out["SeriesIndex"] = val
        # ID3 TXXX frames
        for key in list(rt.keys()):
            upper = str(key).upper()
            if upper == "TXXX:SERIES" and "Series" not in tags_out:
                val = _first_str(getattr(rt[key], "text", rt[key]))
                if val:
                    tags_out["Series"] = val
            elif upper in ("TXXX:SERIES-PART", "TXXX:SERIES_INDEX") and "SeriesIndex" not in tags_out:
                val = _first_str(getattr(rt[key], "text", rt[key]))
                if val:
                    tags_out["SeriesIndex"] = val

    return tags_out


def parse_filename_heuristics(raw_name: str) -> dict[str, str]:
    """Parse Author, Series, SeriesIndex, Title, and Year from a release name."""
    parsed: dict[str, str] = {}
    working = raw_name

    # Extract series like [Mistborn 01] before stripping brackets
    sm = _SERIES_BRACKET_RE.search(working)
    if sm:
        parsed["Series"] = sm.group("series").strip()
        parsed["SeriesIndex"] = sm.group("idx").strip()
        working = working[: sm.start()] + working[sm.end() :]

    year = _extract_year(working)
    if year:
        parsed["Year"] = year
        working = re.sub(rf"[\(\[]\s*{year}\s*[\)\]]", "", working)

    working = _PAREN_JUNK_RE.sub("", working)
    working = _BRACKET_TAG_RE.sub("", working)
    working = re.sub(r"\s{2,}", " ", working).strip(" -_.")

    parts = [p.strip(" -_.") for p in working.split(" - ") if p.strip(" -_.")]
    if len(parts) >= 2:
        parsed["Author"] = parts[0]
        parsed["Title"] = " - ".join(parts[1:])
    elif parts:
        parsed["Title"] = parts[0]

    return parsed


class AudiobookAdapter:
    """Extracts audiobook metadata from embedded audio tags and tracker filenames."""

    name = "audiobook"

    def extract(self, item_path: Path, files: list[Path]) -> AdapterResult:
        audio_files = sorted(f for f in files if f.suffix.lower() in AUDIO_EXTENSIONS)
        is_multi_file = len(audio_files) > 1

        # Include audio files and cover images; exclude other clutter by default
        file_includes: dict[str, bool] = {}
        for f in files:
            is_audio = f.suffix.lower() in AUDIO_EXTENSIONS
            is_cover = f.name.lower() in SIDECAR_IMAGE_NAMES
            file_includes[str(f)] = is_audio or is_cover

        tag_meta: dict[str, str] = {}
        if audio_files:
            tag_meta = _read_audio_tags(audio_files[0], is_multi_file=is_multi_file)

        raw_name = item_path.stem if item_path.is_file() else item_path.name
        heuristic_meta = parse_filename_heuristics(raw_name)

        # Merge: tags take precedence over filename heuristics
        merged: dict[str, str] = {**heuristic_meta, **tag_meta}

        has_tag_author = "Author" in tag_meta
        has_tag_title = "Title" in tag_meta
        if has_tag_author and has_tag_title:
            confidence = 0.95
        elif (has_tag_author or has_tag_title) or ("Author" in heuristic_meta and "Title" in heuristic_meta):
            confidence = 0.75
        elif "Title" in merged:
            confidence = 0.45
        else:
            confidence = 0.2

        return AdapterResult(
            metadata=merged,
            confidence=confidence,
            file_includes=file_includes,
        )
