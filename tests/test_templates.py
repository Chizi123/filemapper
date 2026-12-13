"""Unit tests for template rendering and path sanitization."""

from filemapper.models import SourceFile, SourceItem
from filemapper.templates import render_target_path, sanitize_segment


def _make_item_and_file(name: str, item_rel: str, meta: dict | None = None) -> tuple[SourceItem, SourceFile]:
    item = SourceItem(profile_id=1, name=name, relative_path=name, is_dir=True)
    if meta:
        item.set_metadata(meta)
    sf = SourceFile(
        item_id=1,
        relative_path=f"{name}/{item_rel}",
        item_relative_path=item_rel,
        device_id=1,
        inode=100,
        size=1024,
        mtime_ns=0,
    )
    return item, sf


def test_sanitize_segment_strips_illegal_chars():
    assert sanitize_segment('Book: A/B? "Test" ') == "Book_ A_B_ _Test_"
    assert sanitize_segment("  ..hello..  ") == "hello"


def test_render_with_full_metadata():
    item, sf = _make_item_and_file(
        "Mistborn-01",
        "Part 01.mp3",
        {"Author": "Brandon Sanderson", "Series": "Mistborn", "SeriesIndex": "01", "Title": "The Final Empire", "Year": "2006"},
    )
    rendered = render_target_path(
        "{Author}/{Series}/{SeriesIndex} - {Title} ({Year})/{Filename}", item, sf
    )
    assert rendered == "Brandon Sanderson/Mistborn/01 - The Final Empire (2006)/Part 01.mp3"


def test_render_degrades_gracefully_with_missing_optional_fields():
    item, sf = _make_item_and_file(
        "Standalone Book",
        "book.m4b",
        {"Author": "Andy Weir", "Title": "Project Hail Mary"},
    )
    rendered = render_target_path(
        "{Author}/{Series}/{SeriesIndex} - {Title} ({Year})/{Filename}", item, sf
    )
    assert rendered == "Andy Weir/Project Hail Mary/book.m4b"
