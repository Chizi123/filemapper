"""Unit and integration tests for the Audiobook metadata adapter."""

import os
from pathlib import Path
from types import SimpleNamespace

from sqlmodel import Session, select

from filemapper.adapters.audiobook import AudiobookAdapter, normalize_person_name, parse_filename_heuristics
from filemapper.db import get_engine
from filemapper.models import Profile, Root, RootType, SourceFile, SourceItem
from filemapper.scanner import refresh_profile_metadata, scan_profile


def test_parse_filename_heuristics_series_and_year():
    meta = parse_filename_heuristics(
        "Brandon Sanderson - [Mistborn 01] - The Final Empire (2006) [M4B] [Unabridged]"
    )
    assert meta["Author"] == "Brandon Sanderson"
    assert meta["Series"] == "Mistborn"
    assert meta["SeriesIndex"] == "01"
    assert meta["Title"] == "The Final Empire"
    assert meta["Year"] == "2006"


def test_parse_filename_heuristics_simple():
    meta = parse_filename_heuristics("Andy Weir - Project Hail Mary (2021) [64kbps]")
    assert meta["Author"] == "Andy Weir"
    assert meta["Title"] == "Project Hail Mary"
    assert meta["Year"] == "2021"


def test_audiobook_adapter_reads_tags_with_fallback(monkeypatch, tmp_path: Path):
    book_dir = tmp_path / "Some Messy Folder"
    book_dir.mkdir()
    mp3_1 = book_dir / "01.mp3"
    mp3_2 = book_dir / "02.mp3"
    txt = book_dir / "notes.txt"
    cover = book_dir / "cover.jpg"
    for p in (mp3_1, mp3_2, txt, cover):
        p.write_bytes(b"data")

    def fake_mutagen_file(path, easy=False):
        if easy:
            return SimpleNamespace(
                tags={
                    "albumartist": ["Frank Herbert"],
                    "album": ["Dune"],
                    "title": ["Chapter 01"],
                    "date": ["1965-08-01"],
                }
            )
        return SimpleNamespace(
            tags={
                "TXXX:SERIES": SimpleNamespace(text=["Dune Chronicles"]),
                "TXXX:SERIES-PART": SimpleNamespace(text=["1"]),
            }
        )

    monkeypatch.setattr("filemapper.adapters.audiobook.mutagen.File", fake_mutagen_file)

    adapter = AudiobookAdapter()
    res = adapter.extract(book_dir, [mp3_1, mp3_2, txt, cover])

    assert res.confidence == 0.95
    assert res.metadata["Author"] == "Frank Herbert"
    assert res.metadata["Title"] == "Dune"
    assert res.metadata["Year"] == "1965"
    assert res.metadata["Series"] == "Dune Chronicles"
    assert res.metadata["SeriesIndex"] == "1"
    assert res.file_includes[str(mp3_1)] is True
    assert res.file_includes[str(cover)] is True
    assert res.file_includes[str(txt)] is False


def test_scanner_uses_audiobook_adapter_and_preserves_manual_edits(tmp_path: Path):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    book = src_dir / "Patrick Rothfuss - [Kingkiller 01] - The Name of the Wind (2007) [MP3]"
    book.mkdir()
    (book / "part1.mp3").write_bytes(b"audio")
    (book / "info.txt").write_text("tracker info")

    engine = get_engine(tmp_path / "db.sqlite")
    with Session(engine) as session:
        r_src = Root(name="src", path=str(src_dir), root_type=RootType.SOURCE, device_id=os.stat(src_dir).st_dev)
        r_dst = Root(name="dst", path=str(dst_dir), root_type=RootType.TARGET, device_id=os.stat(dst_dir).st_dev)
        session.add(r_src)
        session.add(r_dst)
        session.commit()
        session.refresh(r_src)
        session.refresh(r_dst)

        prof = Profile(
            name="ab",
            source_root_id=r_src.id,  # type: ignore[arg-type]
            target_root_id=r_dst.id,  # type: ignore[arg-type]
            adapter="audiobook",
            naming_template="{Author}/{Series}/{SeriesIndex} - {Title} ({Year})/{Filename}",
        )
        session.add(prof)
        session.commit()
        session.refresh(prof)

        scan_profile(session, prof)

        item = session.exec(select(SourceItem)).first()
        assert item is not None
        meta = item.get_metadata()
        assert meta["Author"] == "Patrick Rothfuss"
        assert meta["Series"] == "Kingkiller"
        assert meta["SeriesIndex"] == "01"
        assert meta["Title"] == "The Name of the Wind"
        assert meta["Year"] == "2007"
        assert item.confidence == 0.75

        files = session.exec(select(SourceFile)).all()
        by_name = {f.item_relative_path: f.included for f in files}
        assert by_name["part1.mp3"] is True
        assert by_name["info.txt"] is False

        # Manual override should survive re-scan
        meta["Author"] = "Rothfuss, Patrick"
        item.set_metadata(meta)
        session.add(item)
        session.commit()

        scan_profile(session, prof)
        session.refresh(item)
        assert item.get_metadata()["Author"] == "Rothfuss, Patrick"


def test_parse_filename_heuristics_numeric_prefix():
    meta = parse_filename_heuristics("03 - Equal Rites")
    assert meta["Title"] == "Equal Rites"
    assert "Author" not in meta

    meta = parse_filename_heuristics("1969a - Ubik (Daniels)")
    assert meta["Title"].startswith("Ubik")
    assert "Author" not in meta


def test_parse_filename_heuristics_title_by_author():
    meta = parse_filename_heuristics("Snow Crash by Neal Stephenson")
    assert meta["Author"] == "Neal Stephenson"
    assert meta["Title"] == "Snow Crash"

    # "by" inside a real title must not be mistaken for a byline.
    meta = parse_filename_heuristics("Stand by Me")
    assert "Author" not in meta
    assert meta["Title"] == "Stand by Me"


def test_normalize_person_name():
    assert normalize_person_name("Christie, Agatha") == "Agatha Christie"
    assert normalize_person_name("Friedrich Nietzsche (1844-1900)") == "Friedrich Nietzsche"
    # Multi-author strings are not flipped.
    assert normalize_person_name("Edwin G. Burrows, Mike Wallace") == "Edwin G. Burrows, Mike Wallace"


def _mock_tags(monkeypatch, easy_tags):
    def fake_mutagen_file(path, easy=False):
        if easy:
            return SimpleNamespace(tags=easy_tags)
        return SimpleNamespace(tags={})

    monkeypatch.setattr("filemapper.adapters.audiobook.mutagen.File", fake_mutagen_file)


def _extract_with_tags(monkeypatch, tmp_path, dirname, easy_tags, n_files=2):
    book_dir = tmp_path / dirname
    book_dir.mkdir()
    files = []
    for i in range(n_files):
        p = book_dir / f"{i + 1:02d}.mp3"
        p.write_bytes(b"data")
        files.append(p)
    _mock_tags(monkeypatch, easy_tags)
    return AudiobookAdapter().extract(book_dir, files)


def test_adapter_discworld_read_by_artist(tmp_path: Path, monkeypatch):
    res = _extract_with_tags(
        monkeypatch, tmp_path, "04 - Mort",
        {
            "artist": ["Read by Nigel Planer"],
            "album": ["DW04 MORT by Terry Pratchett"],
            "date": ["1987"],
        },
    )
    assert res.metadata["Author"] == "Terry Pratchett"
    assert res.metadata["Narrator"] == "Nigel Planer"
    assert res.metadata["Title"] == "Mort"


def test_adapter_bare_narrator_artist_uses_byline(tmp_path: Path, monkeypatch):
    res = _extract_with_tags(
        monkeypatch, tmp_path, "01 - The Colour Of Magic",
        {
            "artist": ["Nigel Planer"],
            "album": ["DW01 THE COLOUR OF MAGIC by Terry Pratchett"],
            "date": ["1983"],
        },
    )
    assert res.metadata["Author"] == "Terry Pratchett"
    assert res.metadata["Narrator"] == "Nigel Planer"
    assert res.metadata["Title"] == "The Colour Of Magic"


def test_adapter_slash_author_narrator(tmp_path: Path, monkeypatch):
    res = _extract_with_tags(
        monkeypatch, tmp_path, "Herman Melville - Moby Dick",
        {
            "artist": ["Herman Melville/Adams Morgan"],
            "album": ["Moby Dick"],
        },
    )
    assert res.metadata["Author"] == "Herman Melville"
    assert res.metadata["Narrator"] == "Adams Morgan"


def test_adapter_html_entity_junk_artist(tmp_path: Path, monkeypatch):
    res = _extract_with_tags(
        monkeypatch, tmp_path, "Clayton Christensen - How Will You Measure Your Life",
        {
            "artist": ["Clayton M. Christensen/James Allworth/Jeff Woodman/&#169;2012 by HarperCollinsPublishers"],
            "album": ["How Will You Measure Your Life?"],
        },
        n_files=1,
    )
    assert res.metadata["Author"] == "Clayton M. Christensen, James Allworth, Jeff Woodman"
    assert res.metadata["Title"] == "How Will You Measure Your Life?"


def test_adapter_junk_tags_fall_back_to_filename(tmp_path: Path, monkeypatch):
    res = _extract_with_tags(
        monkeypatch, tmp_path, "Adolf Hitler - Mein Kampf",
        {
            "artist": ["01(by Adolf Hitler)"],
            "album": ["AudioBooksForFree.Com"],
            "date": ["2003"],
        },
    )
    assert res.metadata["Author"] == "Adolf Hitler"
    assert res.metadata["Title"] == "Mein Kampf"


def test_adapter_placeholder_tags_fall_back_to_filename(tmp_path: Path, monkeypatch):
    # Broken tagger wrote literal placeholders: artist="Artist", album="Album".
    res = _extract_with_tags(
        monkeypatch, tmp_path, "Noam Chomsky - The War On Terrorism Part 1",
        {
            "artist": ["Artist"],
            "album": ["Album"],
            "title": ["Album"],
        },
        n_files=1,
    )
    assert res.metadata["Author"] == "Noam Chomsky"
    assert res.metadata["Title"] == "The War On Terrorism Part 1"


def test_merge_metadata_repairs_bad_and_preserves_curated():
    adapter = AudiobookAdapter()

    # Narrator-as-author + byline title: repaired from new extraction.
    merged = adapter.merge_metadata(
        {"Author": "Nigel Planer", "Title": "DW01 THE COLOUR OF MAGIC by Terry Pratchett"},
        {"Author": "Terry Pratchett", "Title": "The Colour Of Magic", "Narrator": "Nigel Planer"},
    )
    assert merged["Author"] == "Terry Pratchett"
    assert merged["Title"] == "The Colour Of Magic"
    assert merged["Narrator"] == "Nigel Planer"

    # Slash-joined author/narrator: repaired.
    merged = adapter.merge_metadata(
        {"Author": "Herman Melville/Adams Morgan", "Title": "Moby Dick"},
        {"Author": "Herman Melville", "Title": "Moby Dick", "Narrator": "Adams Morgan"},
    )
    assert merged["Author"] == "Herman Melville"

    # Curated values survive a weaker re-extraction untouched.
    curated = {
        "Author": "Robert Caro",
        "Title": "The Path to Power",
        "Series": "The Years of Lyndon Johnson",
        "SeriesIndex": "01",
        "Year": "1982",
    }
    merged = adapter.merge_metadata(curated, {"Title": "Caro, Robert -- The Years of Lyndon Johnson, Vol. 01= The Path to Power"})
    assert merged == curated

    # A narrator credit inside parens is not a byline: curated title survives.
    gunslinger = "The Gunslinger (revised edition - read by George Guidall)"
    merged = adapter.merge_metadata(
        {"Author": "Stephen King", "Title": gunslinger},
        {"Author": "Stephen King", "Title": "revised edition - read by George Guidall)"},
    )
    assert merged["Title"] == gunslinger

    # "Last, First" is normalized in place.
    merged = adapter.merge_metadata(
        {"Author": "Christie, Agatha", "Title": "And Then There Were None"},
        {"Author": "Agatha Christie", "Title": "And Then There Were None"},
    )
    assert merged["Author"] == "Agatha Christie"


def test_refresh_repairs_bad_metadata_keeps_curated(tmp_path: Path, monkeypatch):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()
    book = src_dir / "04 - Mort"
    book.mkdir()
    (book / "01.mp3").write_bytes(b"audio")
    (book / "02.mp3").write_bytes(b"audio")

    engine = get_engine(tmp_path / "db.sqlite")
    with Session(engine) as session:
        r_src = Root(name="src", path=str(src_dir), root_type=RootType.SOURCE, device_id=os.stat(src_dir).st_dev)
        r_dst = Root(name="dst", path=str(dst_dir), root_type=RootType.TARGET, device_id=os.stat(dst_dir).st_dev)
        session.add(r_src)
        session.add(r_dst)
        session.commit()
        session.refresh(r_src)
        session.refresh(r_dst)

        prof = Profile(
            name="ab",
            source_root_id=r_src.id,  # type: ignore[arg-type]
            target_root_id=r_dst.id,  # type: ignore[arg-type]
            adapter="audiobook",
        )
        session.add(prof)
        session.commit()
        session.refresh(prof)

        scan_profile(session, prof)
        item = session.exec(select(SourceItem)).first()
        assert item is not None
        # Legacy bad ingestion + one curated field.
        item.set_metadata(
            {
                "Author": "Read by Nigel Planer",
                "Title": "DW04 MORT by Terry Pratchett",
                "Series": "Discworld",
            }
        )
        session.add(item)
        session.commit()

        _mock_tags(
            monkeypatch,
            {
                "artist": ["Read by Nigel Planer"],
                "album": ["DW04 MORT by Terry Pratchett"],
                "date": ["1987"],
            },
        )
        res = refresh_profile_metadata(session, prof)
        assert res["changed"] == 1

        session.refresh(item)
        meta = item.get_metadata()
        assert meta["Author"] == "Terry Pratchett"
        assert meta["Title"] == "Mort"
        assert meta["Narrator"] == "Nigel Planer"
        assert meta["Series"] == "Discworld"  # curated field preserved
