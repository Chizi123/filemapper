"""Unit and integration tests for filesystem scanning, linking, rollback, and verification."""

import os
from pathlib import Path

from sqlmodel import Session, select

from filemapper.db import get_engine
from filemapper.linker import (
    apply_item,
    plan_item,
    prune_stale_links,
    relink_changed_items,
    rollback_item,
    verify_profile,
)
from filemapper.models import (
    ItemStatus,
    LinkMode,
    MappingStatus,
    Profile,
    Root,
    RootType,
    SourceFile,
    SourceItem,
    TargetMapping,
)
from filemapper.scanner import scan_profile, split_item


def _setup_env(tmp_path: Path, link_mode: LinkMode = LinkMode.HARDLINK):
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "target"
    src_dir.mkdir()
    dst_dir.mkdir()

    # Multi-file release with ignored files
    book_dir = src_dir / "Brandon Sanderson - Mistborn [M4B]"
    book_dir.mkdir()
    (book_dir / "track01.mp3").write_bytes(b"audio-1")
    (book_dir / "track02.mp3").write_bytes(b"audio-2")
    (book_dir / "release.nfo").write_text("info")
    sample_dir = book_dir / "Sample"
    sample_dir.mkdir()
    (sample_dir / "sample.mp3").write_bytes(b"sample")

    # Single-file release
    (src_dir / "Standalone.m4b").write_bytes(b"standalone-audio")

    db_path = tmp_path / "test.db"
    engine = get_engine(db_path)
    session = Session(engine)

    src_root = Root(name="src", path=str(src_dir), root_type=RootType.SOURCE, device_id=os.stat(src_dir).st_dev)
    dst_root = Root(name="dst", path=str(dst_dir), root_type=RootType.TARGET, device_id=os.stat(dst_dir).st_dev)
    session.add(src_root)
    session.add(dst_root)
    session.commit()
    session.refresh(src_root)
    session.refresh(dst_root)

    profile = Profile(
        name="audiobooks",
        source_root_id=src_root.id,  # type: ignore[arg-type]
        target_root_id=dst_root.id,  # type: ignore[arg-type]
        link_mode=link_mode,
        naming_template="{Author}/{Title}/{Filename}",
    )
    session.add(profile)
    session.commit()
    session.refresh(profile)

    return session, profile, src_dir, dst_dir


def test_scan_indexes_items_and_respects_ignore_globs(tmp_path: Path):
    session, profile, _, _ = _setup_env(tmp_path)
    res = scan_profile(session, profile)

    assert res.items_added == 2
    assert res.files_added == 5  # 4 in folder + 1 standalone

    items = session.exec(select(SourceItem).order_by(SourceItem.name)).all()
    assert len(items) == 2

    folder_item = next(i for i in items if i.is_dir)
    files = session.exec(select(SourceFile).where(SourceFile.item_id == folder_item.id)).all()
    included = {f.item_relative_path: f.included for f in files}
    assert included["track01.mp3"] is True
    assert included["track02.mp3"] is True
    assert included["release.nfo"] is False
    assert included["Sample/sample.mp3"] is False

    # Re-scan is idempotent
    res2 = scan_profile(session, profile)
    assert res2.items_added == 0
    assert res2.items_updated == 2
    assert res2.files_added == 0


def test_hardlink_plan_apply_verify_and_rollback(tmp_path: Path):
    session, profile, src_dir, dst_dir = _setup_env(tmp_path, LinkMode.HARDLINK)
    scan_profile(session, profile)

    item = session.exec(select(SourceItem).where(SourceItem.is_dir == True)).first()  # noqa: E712
    assert item is not None
    item.set_metadata({"Author": "Brandon Sanderson", "Title": "Mistborn"})
    session.add(item)
    session.commit()

    # Dry-run plan
    ops = plan_item(session, profile, item, persist=False)
    assert len(ops) == 2
    assert all(op.action == "HARDLINK" for op in ops)
    assert ops[0].target_relative_path == "Brandon Sanderson/Mistborn/track01.mp3"

    # Apply
    apply_res = apply_item(session, profile, item)
    assert apply_res["applied"] == 2
    assert apply_res["conflicts"] == 0
    assert item.status == ItemStatus.MAPPED

    dst_file = dst_dir / "Brandon Sanderson/Mistborn/track01.mp3"
    src_file = src_dir / "Brandon Sanderson - Mistborn [M4B]/track01.mp3"
    assert dst_file.exists()
    assert not dst_file.is_symlink()
    assert os.stat(dst_file).st_ino == os.stat(src_file).st_ino

    # Re-planning an already applied item yields SKIP
    ops_after = plan_item(session, profile, item, persist=False)
    assert all(op.action == "SKIP" for op in ops_after)

    # Verify healthy
    ver = verify_profile(session, profile)
    assert ver["healthy"] == 2
    assert ver["broken"] == 0

    # Rollback removes target links and prunes empty directories, leaving source intact
    rb = rollback_item(session, profile, item)
    assert rb["unlinked"] == 2
    assert rb["pruned_dirs"] >= 2
    assert not dst_file.exists()
    assert dst_dir.exists()  # target root itself is never deleted
    assert src_file.exists()
    assert item.status == ItemStatus.UNMAPPED


def test_symlink_relative_and_broken_detection(tmp_path: Path):
    session, profile, src_dir, dst_dir = _setup_env(tmp_path, LinkMode.SYMLINK_RELATIVE)
    scan_profile(session, profile)

    item = session.exec(select(SourceItem).where(SourceItem.is_dir == False)).first()  # noqa: E712
    assert item is not None
    item.set_metadata({"Author": "Andy Weir", "Title": "The Martian"})
    session.add(item)
    session.commit()

    apply_res = apply_item(session, profile, item)
    assert apply_res["applied"] == 1

    dst_file = dst_dir / "Andy Weir/The Martian/Standalone.m4b"
    assert dst_file.is_symlink()
    assert not os.path.isabs(os.readlink(dst_file))
    assert dst_file.resolve() == (src_dir / "Standalone.m4b").resolve()

    # Delete source file to simulate broken symlink
    (src_dir / "Standalone.m4b").unlink()
    ver = verify_profile(session, profile)
    assert ver["healthy"] == 0
    assert ver["broken"] == 1

    mapping = session.exec(select(TargetMapping)).first()
    assert mapping is not None
    assert mapping.status == MappingStatus.BROKEN


def test_conflict_detected_when_target_already_exists(tmp_path: Path):
    session, profile, _, dst_dir = _setup_env(tmp_path, LinkMode.HARDLINK)
    scan_profile(session, profile)

    item = session.exec(select(SourceItem).where(SourceItem.is_dir == False)).first()  # noqa: E712
    assert item is not None
    item.set_metadata({"Author": "Andy Weir", "Title": "The Martian"})
    session.add(item)
    session.commit()

    conflict_target = dst_dir / "Andy Weir/The Martian/Standalone.m4b"
    conflict_target.parent.mkdir(parents=True)
    conflict_target.write_bytes(b"unrelated-existing-file")

    ops = plan_item(session, profile, item, persist=False)
    assert len(ops) == 1
    assert ops[0].action == "CONFLICT"


def test_duplicate_file_conflict_suggests_ignoring(tmp_path: Path):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    (src_dir / "Book_Copy_1.m4b").write_bytes(b"identical-audio-payload")
    (src_dir / "Book_Copy_2.m4b").write_bytes(b"identical-audio-payload")

    engine = get_engine(tmp_path / "dup.db")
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
            link_mode=LinkMode.SYMLINK_RELATIVE,
            naming_template="{Author}/{Title}/book.m4b",
        )
        session.add(prof)
        session.commit()
        session.refresh(prof)

        scan_profile(session, prof)
        items = session.exec(select(SourceItem).order_by(SourceItem.name)).all()
        for it in items:
            it.set_metadata({"Author": "Author", "Title": "Same Book"})
            session.add(it)
        session.commit()

        apply_item(session, prof, items[0])
        ops = plan_item(session, prof, items[1], persist=False)
        assert len(ops) == 1
        assert ops[0].action == "CONFLICT"
        assert ops[0].reason is not None
        assert "Identical content" in ops[0].reason
        assert "consider ignoring one" in ops[0].reason
        assert f"#{items[0].id}" in ops[0].reason


def test_split_collection_item_and_rescan_idempotency(tmp_path: Path):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    dickens = src_dir / "Dickens"
    (dickens / "Great Expectations").mkdir(parents=True)
    (dickens / "Great Expectations" / "01.mp3").write_bytes(b"ge")
    (dickens / "Oliver Twist").mkdir(parents=True)
    (dickens / "Oliver Twist" / "01.mp3").write_bytes(b"ot")

    engine = get_engine(tmp_path / "split.db")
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
        items = session.exec(select(SourceItem)).all()
        assert len(items) == 1
        assert items[0].name == "Dickens"

        children = split_item(session, prof, items[0])
        assert len(children) == 2
        assert {c.name for c in children} == {"Great Expectations", "Oliver Twist"}
        assert {c.relative_path for c in children} == {"Dickens/Great Expectations", "Dickens/Oliver Twist"}

        # Re-scanning should keep the 2 split items and NOT recreate "Dickens"
        res2 = scan_profile(session, prof)
        assert res2.items_added == 0
        assert res2.items_updated == 2
        all_items = session.exec(select(SourceItem)).all()
        assert len(all_items) == 2


def test_relink_moves_item_after_metadata_fix(tmp_path: Path):
    session, profile, src_dir, dst_dir = _setup_env(tmp_path, LinkMode.HARDLINK)
    scan_profile(session, profile)

    item = session.exec(select(SourceItem).where(SourceItem.is_dir == True)).first()  # noqa: E712
    assert item is not None
    # Simulate the old narrator-as-author ingestion.
    item.set_metadata({"Author": "Read by Nigel Planer", "Title": "DW04 MORT by Terry Pratchett"})
    session.add(item)
    session.commit()
    apply_item(session, profile, item)
    assert (dst_dir / "Read by Nigel Planer/DW04 MORT by Terry Pratchett/track01.mp3").exists()

    # Agent fixes the tags; remap should move the links to the corrected paths.
    item.set_metadata({"Author": "Terry Pratchett", "Title": "Mort"})
    session.add(item)
    session.commit()

    dry = relink_changed_items(session, profile, dry_run=True)
    assert dry["relinked"] == 0
    assert dry["items"][0]["action"] == "would_relink"

    res = relink_changed_items(session, profile)
    assert res["relinked"] == 1
    assert res["conflicts"] == 0
    assert (dst_dir / "Terry Pratchett/Mort/track01.mp3").exists()
    assert not (dst_dir / "Read by Nigel Planer").exists()  # pruned after rollback
    assert item.status == ItemStatus.MAPPED

    # Second run is a no-op.
    again = relink_changed_items(session, profile)
    assert again["relinked"] == 0
    assert again["unchanged"] == again["checked"]


def test_prune_removes_only_stale_links(tmp_path: Path):
    session, profile, src_dir, dst_dir = _setup_env(tmp_path, LinkMode.HARDLINK)
    scan_profile(session, profile)

    item = session.exec(select(SourceItem).where(SourceItem.is_dir == True)).first()  # noqa: E712
    assert item is not None
    apply_item(session, profile, item)
    kept_rels = sorted(
        m.target_relative_path
        for m in session.exec(
            select(TargetMapping).where(TargetMapping.status == MappingStatus.APPLIED)
        ).all()
    )
    assert len(kept_rels) == 2
    kept = dst_dir / kept_rels[0]
    kept2 = dst_dir / kept_rels[1]
    assert kept.exists() and kept2.exists()

    # Plant stale artifacts of every flavour: orphan hardlink, stray symlink,
    # a stale file nested in otherwise-kept dirs, and empty dirs.
    stale_dir = dst_dir / "Read by Nigel Planer/old"
    stale_dir.mkdir(parents=True)
    (stale_dir / "track01.mp3").write_bytes(b"orphan")
    (kept.parent / "stale.mp3").write_bytes(b"stale")
    os.symlink("../../source", dst_dir / "Read by Nigel Planer/stale-link")
    (dst_dir / "EmptyDir").mkdir()

    dry = prune_stale_links(session, profile, dry_run=True)
    assert dry["removed"] == 0
    assert dry["kept_files"] == 2
    assert set(dry["stale_links"]) == {
        (kept.parent / "stale.mp3").relative_to(dst_dir).as_posix(),
        "Read by Nigel Planer/old/track01.mp3",
        "Read by Nigel Planer/stale-link",
    }
    # Dry-run touches nothing.
    assert (stale_dir / "track01.mp3").exists()
    assert (dst_dir / "EmptyDir").exists()

    res = prune_stale_links(session, profile)
    assert res["removed"] == 3
    assert res["errors"] == []
    assert kept.exists()
    assert kept2.exists()
    assert not (dst_dir / "Read by Nigel Planer").exists()  # stale + emptied, pruned
    assert not (dst_dir / "EmptyDir").exists()  # pre-existing empty, pruned
    assert dst_dir.exists()  # root itself is never pruned

    # Second run is a no-op.
    again = prune_stale_links(session, profile)
    assert again["removed"] == 0
    assert again["stale_links"] == []
    assert again["kept_files"] == 2
