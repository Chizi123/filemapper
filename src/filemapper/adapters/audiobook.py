"""Audiobook metadata adapter using mutagen tags and tracker filename heuristics."""

from __future__ import annotations

import html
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
_READ_BY_RE = re.compile(r"read\s+by\s+(.+)", re.IGNORECASE)
_PAREN_ANNOTATION_RE = re.compile(r"\s*\([^)]*\)")
_BYLINE_RE = re.compile(r"^(.+?)\s+by\s+(.+?)\s*$", re.IGNORECASE)
_CATALOG_PREFIX_RE = re.compile(r"^[A-Za-z]{2,4}\d{1,3}[\s\-]+")
_NUMERIC_SEGMENT_RE = re.compile(r"^\d{1,4}[a-zA-Z]?[.\s]*$")
_DOMAIN_TITLE_RE = re.compile(r"^[^\s]+\.(?:com|net|org|info|co|ru|io|xyz)$", re.IGNORECASE)
_NAME_PARTICLES = {"de", "van", "von", "der", "den", "ter", "le", "la", "di", "da"}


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


def normalize_person_name(raw: str) -> str:
    """Normalize a person name: unescape HTML, strip annotations, flip 'Last, First'."""
    name = html.unescape(raw).strip()
    # Strip parenthetical annotations like "(1844-1900)", "(narrator)", "(Translator)".
    name = _PAREN_ANNOTATION_RE.sub("", name)
    name = re.sub(r"\s{2,}", " ", name).strip(" .,-")
    # "Christie, Agatha" -> "Agatha Christie". Only swap when there is exactly one
    # comma and the left side is a single token (so multi-author strings such as
    # "Edwin G. Burrows, Mike Wallace" are left alone).
    if name.count(",") == 1:
        left, right = (p.strip() for p in name.split(",", 1))
        if left and right and " " not in left:
            name = f"{right} {left}"
    return name.strip()


def _surname(name: str) -> str:
    """Return the lowercased last token of a (possibly multi-) name."""
    cleaned = html.unescape(name).strip()
    last = re.split(r"[,\s&;]+", cleaned)[-1] if cleaned else ""
    return last.strip(".,").lower()


def _looks_like_person_name(name: str) -> bool:
    """Heuristic: name-like string with no digits or structural punctuation."""
    if not name or not name[0].isalpha():
        return False
    if any(c.isdigit() for c in name):
        return False
    if any(c in name for c in "()[]-/\\"):
        return False
    return 1 <= len(name.split()) <= 5


def _is_junk_person_segment(seg: str) -> bool:
    """True for copyright/publisher/TBD fragments found in OverDrive-style artist fields."""
    s = html.unescape(seg).strip()
    if not s:
        return True
    low = s.lower()
    if "©" in s or "&#" in s or "publishers" in low or "publisher" in low:
        return True
    if s == "TBD" or low == "various":
        return True
    # Placeholder values written by broken taggers ("Artist" as the artist name).
    if low in ("artist", "various artists", "unknown artist", "unknown"):
        return True
    # Copyright tails like "2012 by HarperCollinsPublishers" start with a year.
    if re.match(r"^\d{4}\b", s):
        return True
    return False


def _split_person_field(raw: Optional[str]) -> dict[str, str]:
    """Parse an artist/albumartist field into author/narrator hints.

    Handles, in order:
    - "Read by X" whole-field -> narrator X (common on Discworld rips).
    - "Author/Narrator" (2 segments) -> author + narrator.
    - "A/B/C" (3+ clean segments) -> co-authors joined with ", ".
    - Junk segments (copyright/publisher/TBD) are dropped.
    """
    if not raw:
        return {}
    text = html.unescape(raw).strip()
    m = _READ_BY_RE.match(text)
    if m:
        narrator = normalize_person_name(m.group(1))
        return {"narrator": narrator} if narrator else {}

    segments: list[str] = []
    narrator: Optional[str] = None
    for seg in text.split("/"):
        seg = seg.strip()
        if not seg or _is_junk_person_segment(seg):
            continue
        m2 = _READ_BY_RE.match(seg)
        if m2:
            cleaned = normalize_person_name(m2.group(1))
            if cleaned and narrator is None:
                narrator = cleaned
            continue
        cleaned = normalize_person_name(seg)
        if cleaned:
            segments.append(cleaned)

    out: dict[str, str] = {}
    if narrator:
        out["narrator"] = narrator
    if len(segments) == 1:
        out["author"] = segments[0]
    elif len(segments) == 2:
        out["author"] = segments[0]
        out.setdefault("narrator", segments[1])
    elif len(segments) >= 3:
        out["author"] = ", ".join(segments)
    return out


def _is_plausible_byline(candidate: str) -> bool:
    """True if a 'by X' byline looks like a person name (2+ tokens, capitalized)."""
    tokens = candidate.strip().split()
    if len(tokens) < 2:
        return False
    for tok in tokens:
        low = tok.lower().strip(".,")
        if low in _NAME_PARTICLES:
            continue
        if tok[0].isupper() or re.match(r"^[A-Z]\.$", tok):
            continue
        return False
    return True


def _split_title_byline(title: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Split 'Title by Author' into (title, author). Returns (title, None) if no byline."""
    if not title:
        return title, None
    m = _BYLINE_RE.match(title.strip())
    if m:
        # Tolerate a trailing "(Unabridged)"-style suffix on the byline, but reject
        # candidates with stray parens — those are narrator credits embedded in a
        # title ("... (revised edition - read by George Guidall)"), not bylines.
        candidate_raw = re.sub(r"\s*\([^)]*\)\s*$", "", m.group(2).strip()).strip()
        if "(" not in candidate_raw and ")" not in candidate_raw:
            candidate = normalize_person_name(candidate_raw.replace(" & ", ", "))
            if _is_plausible_byline(candidate):
                return m.group(1).strip(), candidate
    return title.strip(), None


def _strip_catalog_prefix(title: str) -> str:
    """Strip labels like 'DW04 ' from the front of a title."""
    return _CATALOG_PREFIX_RE.sub("", title, count=1)


def _author_is_bad(author: str, title: Optional[str] = None) -> bool:
    """True if an existing Author value matches a known-bad ingestion pattern."""
    a = author.strip()
    low = a.lower()
    if not a:
        return True
    if "/" in a or "&#" in a or "&amp;" in low or "©" in a:
        return True
    if _READ_BY_RE.match(a):
        return True
    if a[0].isdigit():  # e.g. "01(by Adolf Hitler)"
        return True
    if "(" in a:  # annotations: "(1844-1900)", "(narrator)", "(Translator)"
        return True
    if low in ("tbd", "various", "artist", "various artists", "unknown artist"):
        return True
    if title and low == title.strip().lower():  # title echoed as artist ("Snow Crash")
        return True
    return False


_JUNK_TITLES = {"album", "unknown album", "unknown"}


def _title_is_bad(title: str) -> bool:
    """True if an existing Title still carries a byline, catalog prefix, or watermark."""
    t = title.strip()
    if not t or t.lower() in _JUNK_TITLES:
        return True
    if _DOMAIN_TITLE_RE.match(t):
        return True
    if _CATALOG_PREFIX_RE.match(t):
        return True
    _, byline = _split_title_byline(t)
    return byline is not None


def _fix_shouty_case(title: str) -> str:
    """Title-case ALL-CAPS tag titles ("MORT" -> "Mort").

    Guarded so legit acronyms/codes survive: only when the whole title is
    uppercase, at least 4 chars, and digit-free.
    """
    if len(title) < 4 or title != title.upper() or any(c.isdigit() for c in title):
        return title
    fixed_words = []
    for word in title.split():
        low = word.lower()
        fixed_words.append(low[0].upper() + low[1:] if low else low)
    return " ".join(fixed_words)


def _read_audio_tags(audio_path: Path, is_multi_file: bool) -> dict[str, str]:
    """Read normalized audiobook metadata from an audio file via mutagen.

    Tag quirks handled here (observed in the real library):
    - Discworld MP3s put the *narrator* in artist and the real author only in the
      album byline ("DW04 MORT by Terry Pratchett").
    - OverDrive rips put "Author/Narrator" or "A/B/Copyright..." in artist.
    - Mein Kampf rips have junk artist ("01(by Adolf Hitler)") and a domain
      watermark as album ("AudioBooksForFree.Com").
    """
    tags_out: dict[str, str] = {}
    try:
        easy = mutagen.File(audio_path, easy=True)
    except Exception:
        easy = None

    albumartist = _first_str(easy.tags.get("albumartist")) if easy is not None and getattr(easy, "tags", None) else None
    artist = _first_str(easy.tags.get("artist")) if easy is not None and getattr(easy, "tags", None) else None
    album = _first_str(easy.tags.get("album")) if easy is not None and getattr(easy, "tags", None) else None
    title_tag = _first_str(easy.tags.get("title")) if easy is not None and getattr(easy, "tags", None) else None
    year = None
    composer_narrator = None
    if easy is not None and getattr(easy, "tags", None):
        t = easy.tags
        year = _extract_year(_first_str(t.get("date")) or _first_str(t.get("originaldate")))
        composer_narrator = _first_str(t.get("composer"))

    # Book title: album wins for multi-file ("Chapter 01" track titles are useless),
    # otherwise album or title.
    raw_title = album if (is_multi_file and album) else (album or title_tag)
    clean_title, byline_author = (None, None)
    if raw_title:
        stripped, byline_author = _split_title_byline(raw_title)
        if stripped:
            clean_title = _fix_shouty_case(_strip_catalog_prefix(stripped))

    # Resolve author from albumartist/artist fields and the title byline.
    author: Optional[str] = None
    narrator: Optional[str] = None
    aa = _split_person_field(albumartist)
    ar = _split_person_field(artist)
    if "author" in aa:
        author = aa["author"]
    elif "author" in ar:
        author = ar["author"]
    narrator = aa.get("narrator") or ar.get("narrator")

    # Discard junk authors: digit-leading junk ("01"), or the title echoed back
    # as artist ("Snow Crash" artist on a Snow Crash album).
    if author:
        if author[0].isdigit():
            author = None
        elif clean_title and author.lower() == clean_title.lower():
            author = None

    # Byline resolution: a "by X" in the title is an authorial byline. If it
    # disagrees (different surname) with the tag author, the tag author is
    # almost certainly the narrator (Discworld pattern) — prefer the byline.
    if byline_author:
        if author and _surname(author) != _surname(byline_author):
            if narrator is None and _looks_like_person_name(author):
                narrator = author
            author = byline_author
        elif not author:
            author = byline_author

    if author:
        tags_out["Author"] = author
    if clean_title and not _DOMAIN_TITLE_RE.match(clean_title) and clean_title.lower() not in _JUNK_TITLES:
        tags_out["Title"] = clean_title
    if year:
        tags_out["Year"] = year
    if narrator:
        tags_out["Narrator"] = narrator
    elif composer_narrator:
        cn = normalize_person_name(composer_narrator)
        if cn:
            tags_out["Narrator"] = cn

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

    parts = [p.strip(" -_.") for p in working.split(" - ") if p.strip(" -_")]
    # Drop a leading track/catalog number segment ("03 - Equal Rites", "1965b - Ubik").
    if len(parts) >= 2 and _NUMERIC_SEGMENT_RE.match(parts[0]):
        parts = parts[1:]

    if len(parts) >= 2:
        parsed["Author"] = normalize_person_name(parts[0])
        parsed["Title"] = " - ".join(parts[1:])
    elif parts:
        # Single segment: try "Title by Author" (e.g. "Snow Crash by Neal Stephenson").
        title, byline = _split_title_byline(parts[0])
        parsed["Title"] = title or parts[0]
        if byline:
            parsed["Author"] = byline

    return parsed


class AudiobookAdapter:
    """Extracts audiobook metadata from embedded audio tags and tracker filenames."""

    name = "audiobook"

    def merge_metadata(self, old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
        """Merge freshly extracted metadata into existing (possibly curated) metadata.

        Existing values win unless they match a known-bad ingestion pattern
        (narrator-as-author, slash-joined fields, HTML junk, byline left in the
        title, catalog prefixes). Missing fields are filled from the new
        extraction. Cosmetic normalization (name flips, shouty-case) is applied
        to kept values. This preserves manual/agent tagging while repairing
        systematic adapter mistakes.
        """
        merged: dict[str, Any] = dict(old)

        old_author = merged.get("Author")
        new_author = new.get("Author")
        old_title = merged.get("Title")
        # Cross-field signal: the new extraction demoted the old author to
        # Narrator (bare narrator in artist, real author only in the byline).
        demoted = (
            bool(old_author)
            and bool(new.get("Narrator"))
            and str(new["Narrator"]).strip().lower() == str(old_author).strip().lower()
            and bool(new_author)
            and _surname(str(new_author)) != _surname(str(old_author))
        )
        if old_author is None or _author_is_bad(str(old_author), old_title if isinstance(old_title, str) else None) or demoted:
            if new_author:
                merged["Author"] = new_author
            elif old_author is not None:
                merged["Author"] = normalize_person_name(str(old_author))
        else:
            merged["Author"] = normalize_person_name(str(old_author))

        if old_title is None or _title_is_bad(str(old_title)):
            if new.get("Title"):
                merged["Title"] = new["Title"]
        elif merged.get("Title"):
            merged["Title"] = _fix_shouty_case(str(merged["Title"]))

        # Additive fill for remaining fields; never overwrite curated values.
        for key, val in new.items():
            if key not in merged or merged[key] in (None, ""):
                merged[key] = val

        return merged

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

        # Same surname from filename and tags (e.g. "Neal Stephenson" vs mis-tagged
        # "Neal Town Stephenson"): tracker filenames are usually the cleaner spelling.
        tag_author = tag_meta.get("Author")
        heur_author = heuristic_meta.get("Author")
        if tag_author and heur_author and tag_author != heur_author:
            if _surname(tag_author) == _surname(heur_author):
                tag_meta["Author"] = heur_author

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
