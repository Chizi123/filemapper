"""Dry-run planner, hardlink/symlink executor, rollback, and verification."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from sqlmodel import Session, select

from filemapper.models import (
    ItemStatus,
    Job,
    LinkMode,
    MappingStatus,
    Profile,
    Root,
    SourceFile,
    SourceItem,
    TargetMapping,
    utcnow,
)
from filemapper.templates import render_target_path


@dataclass
class PlannedOp:
    action: str  # HARDLINK | SYMLINK_RELATIVE | SYMLINK_ABSOLUTE | SKIP | CONFLICT
    source_file_id: int
    source_path: str
    target_path: str
    target_relative_path: str
    reason: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


def _get_roots(session: Session, profile: Profile) -> tuple[Root, Root]:
    src_root = session.get(Root, profile.source_root_id)
    dst_root = session.get(Root, profile.target_root_id)
    if src_root is None or dst_root is None:
        raise ValueError("Profile references missing source or target root")
    return src_root, dst_root


def _get_target_device_id(target_root_path: Path) -> Optional[int]:
    """Return st_dev for target_root or its nearest existing ancestor."""
    cur = target_root_path
    while not cur.exists():
        if cur.parent == cur:
            return None
        cur = cur.parent
    return os.stat(cur).st_dev


def _file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _describe_existing_target_conflict(
    session: Session,
    profile_id: int,
    src_abs: Path,
    dst_abs: Path,
    target_rel: str,
) -> str:
    """Build an informative conflict message comparing source with the existing target."""
    owner = session.exec(
        select(TargetMapping).where(
            TargetMapping.profile_id == profile_id,
            TargetMapping.target_relative_path == target_rel,
            TargetMapping.status == MappingStatus.APPLIED,
        )
    ).first()
    owner_hint = ""
    if owner is not None:
        owner_sf = session.get(SourceFile, owner.source_file_id)
        if owner_sf is not None:
            owner_item = session.get(SourceItem, owner_sf.item_id)
            if owner_item is not None:
                owner_hint = f" (owned by item #{owner_item.id} '{owner_item.relative_path}')"

    try:
        src_size = src_abs.stat().st_size
        dst_size = dst_abs.stat().st_size
        if src_size == dst_size:
            if src_size <= 64 * 1024 * 1024 and _file_sha256(src_abs) == _file_sha256(dst_abs):
                return f"Identical content (same size & sha256) as existing target{owner_hint}; consider ignoring one"
            return f"Probable duplicate (same size: {src_size} bytes) as existing target{owner_hint}; consider ignoring one"
    except OSError:
        pass

    return f"Target path already exists on disk{owner_hint}"
def _is_already_linked(src_abs: Path, dst_abs: Path, mode: LinkMode) -> bool:
    if not os.path.lexists(dst_abs):
        return False
    if mode == LinkMode.HARDLINK:
        if os.path.islink(dst_abs) or not src_abs.exists():
            return False
        s_stat = os.stat(src_abs)
        d_stat = os.stat(dst_abs)
        return s_stat.st_dev == d_stat.st_dev and s_stat.st_ino == d_stat.st_ino
    else:
        if not os.path.islink(dst_abs):
            return False
        try:
            return dst_abs.resolve() == src_abs.resolve()
        except OSError:
            return False


def plan_item(
    session: Session,
    profile: Profile,
    item: SourceItem,
    link_mode: Optional[LinkMode] = None,
    persist: bool = True,
) -> list[PlannedOp]:
    """Compute a dry-run plan of link operations for all included files of an item."""
    src_root, dst_root = _get_roots(session, profile)
    mode = link_mode or profile.link_mode
    src_root_path = Path(src_root.path)
    dst_root_path = Path(dst_root.path)
    target_dev = _get_target_device_id(dst_root_path)

    files = session.exec(
        select(SourceFile)
        .where(SourceFile.item_id == item.id, SourceFile.included == True)  # noqa: E712
        .order_by(SourceFile.relative_path)
    ).all()

    ops: list[PlannedOp] = []
    seen_targets: set[str] = set()

    for sf in files:
        target_rel = render_target_path(profile.naming_template, item, sf)
        src_abs = src_root_path / sf.relative_path
        dst_abs = dst_root_path / target_rel

        action = mode.value.upper()
        reason: Optional[str] = None

        if target_rel in seen_targets:
            action = "CONFLICT"
            reason = f"Duplicate target path within item: {target_rel}"
        elif not src_abs.exists():
            action = "CONFLICT"
            reason = "Source file does not exist on disk"
        elif mode == LinkMode.HARDLINK and target_dev is not None and sf.device_id != target_dev:
            action = "CONFLICT"
            reason = (
                f"Cross-device hardlink not possible (source dev={sf.device_id}, "
                f"target dev={target_dev}); use symlink mode"
            )
        elif _is_already_linked(src_abs, dst_abs, mode):
            action = "SKIP"
            reason = "Already linked"
        elif os.path.lexists(dst_abs):
            action = "CONFLICT"
            reason = _describe_existing_target_conflict(
                session, profile.id, src_abs, dst_abs, target_rel  # type: ignore[arg-type]
            )

        seen_targets.add(target_rel)
        op = PlannedOp(
            action=action,
            source_file_id=sf.id,  # type: ignore[arg-type]
            source_path=str(src_abs),
            target_path=str(dst_abs),
            target_relative_path=target_rel,
            reason=reason,
        )
        ops.append(op)

        if persist:
            existing_mapping = session.exec(
                select(TargetMapping).where(
                    TargetMapping.profile_id == profile.id,
                    TargetMapping.source_file_id == sf.id,
                )
            ).first()
            status = MappingStatus.CONFLICT if action == "CONFLICT" else (
                MappingStatus.APPLIED if action == "SKIP" else MappingStatus.PLANNED
            )
            if existing_mapping is None:
                existing_mapping = TargetMapping(
                    profile_id=profile.id,  # type: ignore[arg-type]
                    source_file_id=sf.id,  # type: ignore[arg-type]
                    target_relative_path=target_rel,
                    link_type=mode,
                    status=status,
                    error_message=reason if action == "CONFLICT" else None,
                )
            else:
                existing_mapping.target_relative_path = target_rel
                existing_mapping.link_type = mode
                existing_mapping.status = status
                existing_mapping.error_message = reason if action == "CONFLICT" else None
            session.add(existing_mapping)

    if persist:
        session.commit()

    return ops


def apply_item(
    session: Session,
    profile: Profile,
    item: SourceItem,
    link_mode: Optional[LinkMode] = None,
) -> dict:
    """Execute planned link operations for an item."""
    mode = link_mode or profile.link_mode
    ops = plan_item(session, profile, item, link_mode=mode, persist=True)

    applied = 0
    skipped = 0
    conflicts = 0

    for op in ops:
        if op.action == "CONFLICT":
            conflicts += 1
            continue
        if op.action == "SKIP":
            skipped += 1
            continue

        src_abs = Path(op.source_path)
        dst_abs = Path(op.target_path)
        dst_abs.parent.mkdir(parents=True, exist_ok=True)

        mapping = session.exec(
            select(TargetMapping).where(
                TargetMapping.profile_id == profile.id,
                TargetMapping.source_file_id == op.source_file_id,
            )
        ).first()

        try:
            if mode == LinkMode.HARDLINK:
                os.link(src_abs, dst_abs)
            elif mode == LinkMode.SYMLINK_RELATIVE:
                rel_src = os.path.relpath(src_abs, start=dst_abs.parent)
                os.symlink(rel_src, dst_abs)
            elif mode == LinkMode.SYMLINK_ABSOLUTE:
                os.symlink(src_abs, dst_abs)

            applied += 1
            if mapping is not None:
                mapping.status = MappingStatus.APPLIED
                mapping.error_message = None
                mapping.applied_at = utcnow()
                session.add(mapping)
        except OSError as exc:
            conflicts += 1
            if mapping is not None:
                mapping.status = MappingStatus.CONFLICT
                mapping.error_message = str(exc)
                session.add(mapping)

    if conflicts == 0 and (applied > 0 or skipped > 0):
        item.status = ItemStatus.MAPPED
        item.updated_at = utcnow()
        session.add(item)

    summary = {
        "item_id": item.id,
        "item_name": item.name,
        "applied": applied,
        "skipped": skipped,
        "conflicts": conflicts,
        "operations": [op.to_dict() for op in ops],
    }
    session.add(
        Job(
            job_type="apply",
            profile_id=profile.id,
            status="completed" if conflicts == 0 else "completed_with_conflicts",
            summary_json=json.dumps({"item_id": item.id, "applied": applied, "skipped": skipped, "conflicts": conflicts}),
        )
    )
    session.commit()
    return summary


def _prune_empty_parents(path: Path, stop_at: Path) -> int:
    """Remove empty directories upward until stop_at (never deleting stop_at)."""
    removed = 0
    cur = path
    stop_resolved = stop_at.resolve()
    while cur.resolve() != stop_resolved:
        try:
            cur.rmdir()
            removed += 1
            cur = cur.parent
        except OSError:
            break
    return removed


def rollback_item(session: Session, profile: Profile, item: SourceItem) -> dict:
    """Remove applied target links for an item and prune empty target directories."""
    _, dst_root = _get_roots(session, profile)
    dst_root_path = Path(dst_root.path)

    files = session.exec(select(SourceFile).where(SourceFile.item_id == item.id)).all()
    file_ids = [f.id for f in files if f.id is not None]

    unlinked = 0
    pruned_dirs = 0

    if file_ids:
        mappings = session.exec(
            select(TargetMapping).where(
                TargetMapping.profile_id == profile.id,
                TargetMapping.source_file_id.in_(file_ids),  # type: ignore[attr-defined]
            )
        ).all()

        for m in mappings:
            dst_abs = dst_root_path / m.target_relative_path
            if os.path.lexists(dst_abs):
                os.unlink(dst_abs)
                unlinked += 1
                pruned_dirs += _prune_empty_parents(dst_abs.parent, dst_root_path)
            session.delete(m)

    item.status = ItemStatus.UNMAPPED
    item.updated_at = utcnow()
    session.add(item)
    session.add(
        Job(
            job_type="rollback",
            profile_id=profile.id,
            status="completed",
            summary_json=json.dumps({"item_id": item.id, "unlinked": unlinked, "pruned_dirs": pruned_dirs}),
        )
    )
    session.commit()

    return {
        "item_id": item.id,
        "item_name": item.name,
        "unlinked": unlinked,
        "pruned_dirs": pruned_dirs,
    }


def relink_changed_items(session: Session, profile: Profile, dry_run: bool = False) -> dict:
    """Move links for MAPPED items whose rendered target paths have changed.

    This is the general bridge between metadata corrections and the filesystem:
    after an agent fixes tags (`items update`) or the adapter improves
    (`scan --force`), an item's template-rendered paths may differ from the
    applied mappings. Such items are rolled back and re-applied so the target
    tree matches current metadata. Items whose paths are unchanged are skipped.
    """
    items = session.exec(
        select(SourceItem).where(
            SourceItem.profile_id == profile.id,
            SourceItem.status == ItemStatus.MAPPED,
        )
    ).all()

    checked = 0
    unchanged = 0
    relinked = 0
    conflicts = 0
    details: list[dict] = []

    for item in items:
        checked += 1
        files = session.exec(
            select(SourceFile).where(
                SourceFile.item_id == item.id, SourceFile.included == True  # noqa: E712
            )
        ).all()
        desired = {sf.id: render_target_path(profile.naming_template, item, sf) for sf in files}
        file_ids = [f.id for f in files if f.id is not None]
        stored: dict[int, str] = {}
        if file_ids:
            mappings = session.exec(
                select(TargetMapping).where(
                    TargetMapping.profile_id == profile.id,
                    TargetMapping.source_file_id.in_(file_ids),  # type: ignore[arg-type]
                    TargetMapping.status == MappingStatus.APPLIED,
                )
            ).all()
            stored = {m.source_file_id: m.target_relative_path for m in mappings}

        if desired == stored:
            unchanged += 1
            continue

        changed_paths = [
            {"source_file_id": fid, "from": stored.get(fid), "to": path}
            for fid, path in desired.items()
            if stored.get(fid) != path
        ]
        if dry_run:
            details.append(
                {"item_id": item.id, "item_name": item.name, "action": "would_relink", "changes": changed_paths}
            )
            continue

        rollback_item(session, profile, item)
        session.refresh(item)
        res = apply_item(session, profile, item)
        relinked += 1
        conflicts += res["conflicts"]
        details.append(
            {
                "item_id": item.id,
                "item_name": item.name,
                "action": "relinked",
                "applied": res["applied"],
                "conflicts": res["conflicts"],
                "changes": changed_paths,
            }
        )

    return {
        "profile": profile.name,
        "dry_run": dry_run,
        "checked": checked,
        "unchanged": unchanged,
        "relinked": relinked,
        "conflicts": conflicts,
        "items": details,
    }


def verify_profile(session: Session, profile: Profile) -> dict:
    """Verify all applied mappings for a profile and mark broken links."""
    src_root, dst_root = _get_roots(session, profile)
    src_root_path = Path(src_root.path)
    dst_root_path = Path(dst_root.path)

    mappings = session.exec(
        select(TargetMapping).where(
            TargetMapping.profile_id == profile.id,
            TargetMapping.status == MappingStatus.APPLIED,
        )
    ).all()

    healthy = 0
    broken_list: list[dict] = []

    for m in mappings:
        sf = session.get(SourceFile, m.source_file_id)
        dst_abs = dst_root_path / m.target_relative_path
        reason: Optional[str] = None

        if sf is None:
            reason = "SourceFile record missing"
        else:
            src_abs = src_root_path / sf.relative_path
            if not os.path.lexists(dst_abs):
                reason = "Target file missing on disk"
            elif m.link_type == LinkMode.HARDLINK:
                if not src_abs.exists():
                    reason = "Source file missing on disk"
                elif os.path.islink(dst_abs):
                    reason = "Expected hardlink but found symlink"
                else:
                    s_st = os.stat(src_abs)
                    d_st = os.stat(dst_abs)
                    if s_st.st_dev != d_st.st_dev or s_st.st_ino != d_st.st_ino:
                        reason = "Target inode no longer matches source inode"
            else:
                if not os.path.islink(dst_abs):
                    reason = "Expected symlink but found regular file"
                elif not dst_abs.exists():
                    reason = "Broken symlink (target does not exist)"

        if reason is not None:
            m.status = MappingStatus.BROKEN
            m.error_message = reason
            session.add(m)
            broken_list.append(
                {
                    "mapping_id": m.id,
                    "target_relative_path": m.target_relative_path,
                    "reason": reason,
                }
            )
        else:
            healthy += 1

    session.add(
        Job(
            job_type="verify",
            profile_id=profile.id,
            status="completed",
            summary_json=json.dumps({"healthy": healthy, "broken": len(broken_list)}),
        )
    )
    session.commit()

    return {
        "profile": profile.name,
        "healthy": healthy,
        "broken": len(broken_list),
        "broken_mappings": broken_list,
    }
