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


def test_render_flattens_disc_subfolders():
    # "(Disc 01)"-style release folders (Dirk Gently pattern)
    item, sf = _make_item_and_file(
        "Dirk Gently",
        "(1) Dirk Gentley's Holistic Detective Agency (Disc 01)/Track 01.mp3",
        {"Author": "Douglas Adams", "Title": "Dirk Gently's Holistic Detective Agency"},
    )
    rendered = render_target_path("{Author}/{Title}/{ItemRelativePath}", item, sf)
    assert rendered == (
        "Douglas Adams/Dirk Gently's Holistic Detective Agency/Disc 01 - Track 01.mp3"
    )

    # Trailing "Disc 1" without parens (Of Mice and Men pattern)
    item, sf = _make_item_and_file(
        "Of Mice and Men",
        "Of Mice and Men - John Steinbeck Disc 2/01 - Disc 2a.mp3",
        {"Author": "John Steinbeck", "Title": "Of Mice and Men"},
    )
    rendered = render_target_path("{Author}/{Title}/{ItemRelativePath}", item, sf)
    assert rendered == "John Steinbeck/Of Mice and Men/Disc 02 - 01 - Disc 2a.mp3"

    # Bare CD segments
    item, sf = _make_item_and_file("X", "CD2/track.mp3", {"Author": "A", "Title": "T"})
    rendered = render_target_path("{Author}/{Title}/{ItemRelativePath}", item, sf)
    assert rendered == "A/T/Disc 02 - track.mp3"

    # Bare "Part NN" segments (Bonfire of the Vanities pattern)
    item, sf = _make_item_and_file(
        "Bonfire",
        "Part 02/Bonfire of the Vanities Part 2 01 of 14.mp3",
        {"Author": "Tom Wolfe", "Title": "Bonfire of the Vanities"},
    )
    rendered = render_target_path("{Author}/{Title}/{ItemRelativePath}", item, sf)
    assert rendered == (
        "Tom Wolfe/Bonfire of the Vanities/Part 02 - Bonfire of the Vanities Part 2 01 of 14.mp3"
    )


def test_render_preserves_non_disc_subfolders_and_flat_files():
    item, sf = _make_item_and_file(
        "X", "Extras/Bonus Track.mp3", {"Author": "A", "Title": "T"}
    )
    rendered = render_target_path("{Author}/{Title}/{ItemRelativePath}", item, sf)
    assert rendered == "A/T/Extras/Bonus Track.mp3"

    # A "Part ..." segment that is not a bare part number is a real subfolder.
    item, sf = _make_item_and_file(
        "X", "Part 1 - Being a Reprint/file.mp3", {"Author": "A", "Title": "T"}
    )
    rendered = render_target_path("{Author}/{Title}/{ItemRelativePath}", item, sf)
    assert rendered == "A/T/Part 1 - Being a Reprint/file.mp3"

    item, sf = _make_item_and_file("X", "01.mp3", {"Author": "A", "Title": "T"})
    rendered = render_target_path("{Author}/{Title}/{ItemRelativePath}", item, sf)
    assert rendered == "A/T/01.mp3"
