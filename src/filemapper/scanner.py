"""Filesystem scanner and inode tracker for FileMapper."""

from __future__ import annotations

import fnmatch
import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path

from sqlmodel import Session, select

from filemapper.adapters import get_adapter
from filemapper.models import (
    Job,
    MappingStatus,
    Profile,
    Root,
    SourceFile,
    SourceItem,
    TargetMapping,
    utcnow,
)


@dataclass
class ScanResult:
    profile: str
    source_root: str
    items_added: int = 0
    items_updated: int = 0
    files_added: int = 0
    files_updated: int = 0
    files_missing: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def matches_ignore_globs(rel_path: str, globs: list[str]) -> bool:
    """Return True if rel_path or its basename matches any ignore glob."""
    name = Path(rel_path).name
    posix_path = Path(rel_path).as_posix()
    for pattern in globs:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(posix_path, pattern):
            return True
    return False


def _upsert_source_file(
    session: Session,
    item: SourceItem,
    rel_to_root: str,
    rel_to_item: str,
    stat_res: os.stat_result,
    ignore_globs: list[str],
    result: ScanResult,
    adapter_included: bool = True,
) -> None:
    existing = session.exec(
        select(SourceFile).where(
            SourceFile.item_id == item.id,
            SourceFile.relative_path == rel_to_root,
        )
    ).first()

    if existing is None:
        included = adapter_included and (not matches_ignore_globs(rel_to_item, ignore_globs))
        sf = SourceFile(
            item_id=item.id,  # type: ignore[arg-type]
            relative_path=rel_to_root,
            item_relative_path=rel_to_item,
            device_id=stat_res.st_dev,
            inode=stat_res.st_ino,
            size=stat_res.st_size,
            mtime_ns=stat_res.st_mtime_ns,
            included=included,
        )
        session.add(sf)
        result.files_added += 1
    else:
        changed = (
            existing.device_id != stat_res.st_dev
            or existing.inode != stat_res.st_ino
            or existing.size != stat_res.st_size
            or existing.mtime_ns != stat_res.st_mtime_ns
        )
        if changed:
            existing.device_id = stat_res.st_dev
            existing.inode = stat_res.st_ino
            existing.size = stat_res.st_size
            existing.mtime_ns = stat_res.st_mtime_ns
            session.add(existing)
            result.files_updated += 1


def _scan_single_entry(
    session: Session,
    profile: Profile,
    root_path: Path,
    entry: Path,
    rel_item_path: str,
    ignore_globs: list[str],
    adapter: object,
    result: ScanResult,
    seen_file_paths_by_item: dict[int, set[str]],
) -> SourceItem:
    item = session.exec(
        select(SourceItem).where(
            SourceItem.profile_id == profile.id,
            SourceItem.relative_path == rel_item_path,
        )
    ).first()

    is_new_item = item is None
    if item is None:
        item = SourceItem(
            profile_id=profile.id,  # type: ignore[arg-type]
            name=entry.name,
            relative_path=rel_item_path,
            is_dir=entry.is_dir(),
        )
        session.add(item)
        session.flush()
        result.items_added += 1
    else:
        item.updated_at = utcnow()
        session.add(item)
        result.items_updated += 1

    assert item.id is not None
    discovered_files: list[Path] = []
    if entry.is_file():
        discovered_files.append(entry)
    elif entry.is_dir():
        for dirpath, dirnames, filenames in os.walk(entry, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for fname in filenames:
                fpath = Path(dirpath) / fname
                if fpath.is_file():
                    discovered_files.append(fpath)

    adapter_res = adapter.extract(entry, discovered_files)  # type: ignore[attr-defined]
    if is_new_item or item.metadata_json == "{}":
        item.set_metadata(adapter_res.metadata)
        item.confidence = adapter_res.confidence
        session.add(item)

    seen_paths: set[str] = set()
    for fpath in discovered_files:
        rel_to_root = fpath.relative_to(root_path).as_posix()
        rel_to_item = fpath.name if entry.is_file() else fpath.relative_to(entry).as_posix()
        st = os.stat(fpath, follow_symlinks=False)
        adapter_inc = adapter_res.file_includes.get(str(fpath), True)
        _upsert_source_file(
            session,
            item,
            rel_to_root,
            rel_to_item,
            st,
            ignore_globs,
            result,
            adapter_included=adapter_inc,
        )
        seen_paths.add(rel_to_root)

    seen_file_paths_by_item[item.id] = seen_paths
    return item


def split_item(session: Session, profile: Profile, item: SourceItem) -> list[SourceItem]:
    """Split a directory SourceItem into one SourceItem per immediate child entry."""
    if not item.is_dir:
        raise ValueError(f"Item {item.id} ('{item.name}') is a file, not a directory")

    existing_mappings = session.exec(
        select(TargetMapping)
        .join(SourceFile, TargetMapping.source_file_id == SourceFile.id)  # type: ignore[arg-type]
        .where(SourceFile.item_id == item.id)
    ).all()
    if existing_mappings:
        raise ValueError(
            f"Item {item.id} already has target mappings; rollback before splitting"
        )

    source_root = session.get(Root, profile.source_root_id)
    if source_root is None:
        raise ValueError(f"Source root {profile.source_root_id} not found")

    root_path = Path(source_root.path)
    item_path = root_path / item.relative_path
    if not item_path.is_dir():
        raise FileNotFoundError(f"Item directory does not exist: {item_path}")

    ignore_globs = profile.get_ignore_globs()
    adapter = get_adapter(profile.adapter)
    result = ScanResult(profile=profile.name, source_root=str(root_path))
    seen: dict[int, set[str]] = {}

    # Remove old parent item and its SourceFiles (re-created under each child)
    old_files = session.exec(select(SourceFile).where(SourceFile.item_id == item.id)).all()
    for sf in old_files:
        session.delete(sf)
    session.delete(item)
    session.flush()

    created: list[SourceItem] = []
    for child in sorted(item_path.iterdir(), key=lambda p: p.name):
        if matches_ignore_globs(child.name, ignore_globs):
            continue
        if not (child.is_dir() or child.is_file()):
            continue
        rel_child = child.relative_to(root_path).as_posix()
        child_item = _scan_single_entry(
            session, profile, root_path, child, rel_child,
            ignore_globs, adapter, result, seen,
        )
        created.append(child_item)

    session.commit()
    return created


def scan_profile(session: Session, profile: Profile) -> ScanResult:
    """Scan the source root of a profile and index items and files by inode."""
    source_root = session.get(Root, profile.source_root_id)
    if source_root is None:
        raise ValueError(f"Source root {profile.source_root_id} not found")

    root_path = Path(source_root.path)
    if not root_path.is_dir():
        raise FileNotFoundError(f"Source root directory does not exist: {root_path}")

    source_root.device_id = os.stat(root_path).st_dev
    session.add(source_root)

    ignore_globs = profile.get_ignore_globs()
    adapter = get_adapter(profile.adapter)
    result = ScanResult(profile=profile.name, source_root=str(root_path))
    seen_file_paths_by_item: dict[int, set[str]] = {}

    for entry in sorted(root_path.iterdir(), key=lambda p: p.name):
        if matches_ignore_globs(entry.name, ignore_globs):
            continue
        if not (entry.is_dir() or entry.is_file()):
            continue

        rel_item_path = entry.name

        # If this top-level folder was previously split into child SourceItems,
        # scan each existing child item instead of recreating the parent collection.
        split_children = []
        if entry.is_dir():
            prefix = f"{rel_item_path}/"
            split_children = list(
                session.exec(
                    select(SourceItem).where(
                        SourceItem.profile_id == profile.id,
                        SourceItem.relative_path.startswith(prefix),  # type: ignore[attr-defined]
                    )
                ).all()
            )

        if split_children:
            for child_item in split_children:
                child_entry = root_path / child_item.relative_path
                if not child_entry.exists():
                    continue
                _scan_single_entry(
                    session, profile, root_path, child_entry, child_item.relative_path,
                    ignore_globs, adapter, result, seen_file_paths_by_item,
                )
            continue

        _scan_single_entry(
            session, profile, root_path, entry, rel_item_path,
            ignore_globs, adapter, result, seen_file_paths_by_item,
        )

    # Check for missing files on disk within scanned items
    for item_id, seen_paths in seen_file_paths_by_item.items():
        existing_files = session.exec(
            select(SourceFile).where(SourceFile.item_id == item_id)
        ).all()
        for sf in existing_files:
            if sf.relative_path not in seen_paths:
                result.files_missing += 1
                mappings = session.exec(
                    select(TargetMapping).where(TargetMapping.source_file_id == sf.id)
                ).all()
                if mappings:
                    for m in mappings:
                        m.status = MappingStatus.BROKEN
                        m.error_message = "Source file missing during scan"
                        session.add(m)
                else:
                    session.delete(sf)

    job = Job(
        job_type="scan",
        profile_id=profile.id,
        status="completed",
        summary_json=json.dumps(result.to_dict()),
    )
    session.add(job)
    session.commit()
    return result


def _discover_files(entry: Path) -> list[Path]:
    """List all files under a scan entry (the file itself, or everything beneath it)."""
    if entry.is_file():
        return [entry]
    discovered: list[Path] = []
    if entry.is_dir():
        for dirpath, dirnames, filenames in os.walk(entry, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for fname in filenames:
                fpath = Path(dirpath) / fname
                if fpath.is_file():
                    discovered.append(fpath)
    return discovered


def refresh_profile_metadata(session: Session, profile: Profile, dry_run: bool = False) -> dict:
    """Re-extract metadata for all items in a profile and merge conservatively.

    Unlike a rescan (which never touches existing metadata), refresh re-runs the
    profile's adapter and merges the result through the adapter's optional
    ``merge_metadata(old, new)`` hook. Adapters without the hook keep existing
    values and only fill gaps. This makes improved adapters (or agent tagging)
    safe to apply over curated libraries: known-bad values are repaired, good
    values are preserved. Pair with ``relink_changed_items`` to move files.
    """
    source_root = session.get(Root, profile.source_root_id)
    if source_root is None:
        raise ValueError(f"Source root {profile.source_root_id} not found")
    root_path = Path(source_root.path)
    adapter = get_adapter(profile.adapter)
    merge_fn = getattr(adapter, "merge_metadata", None)

    items = session.exec(
        select(SourceItem).where(SourceItem.profile_id == profile.id).order_by(SourceItem.id)
    ).all()

    checked = 0
    changed = 0
    skipped_missing = 0
    details: list[dict] = []

    for item in items:
        entry = root_path / item.relative_path
        if not entry.exists():
            skipped_missing += 1
            continue
        checked += 1
        old_meta = item.get_metadata()
        res = adapter.extract(entry, _discover_files(entry))  # type: ignore[attr-defined]

        if merge_fn is not None:
            merged = merge_fn(old_meta, res.metadata)
        else:
            merged = dict(old_meta)
            for key, val in res.metadata.items():
                if key not in merged or merged[key] in (None, ""):
                    merged[key] = val

        if merged != old_meta:
            changed += 1
            details.append(
                {"item_id": item.id, "item_name": item.name, "before": old_meta, "after": merged}
            )
            if not dry_run:
                item.set_metadata(merged)
                item.confidence = res.confidence
                item.updated_at = utcnow()
                session.add(item)

    if not dry_run:
        session.add(
            Job(
                job_type="refresh",
                profile_id=profile.id,
                status="completed",
                summary_json=json.dumps(
                    {"checked": checked, "changed": changed, "skipped_missing": skipped_missing}
                ),
            )
        )
        session.commit()

    return {
        "profile": profile.name,
        "dry_run": dry_run,
        "checked": checked,
        "changed": changed,
        "skipped_missing": skipped_missing,
        "items": details,
    }
