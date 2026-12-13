"""Unit and integration tests for the Audiobook metadata adapter."""

import os
from pathlib import Path
from types import SimpleNamespace

from sqlmodel import Session, select

from filemapper.adapters.audiobook import AudiobookAdapter, parse_filename_heuristics
from filemapper.db import get_engine
from filemapper.models import Profile, Root, RootType, SourceFile, SourceItem
from filemapper.scanner import scan_profile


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
