"""SQLite data models for FileMapper."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """Return timezone-aware UTC now."""
    return datetime.now(timezone.utc)


class RootType(str, Enum):
    SOURCE = "source"
    TARGET = "target"


class LinkMode(str, Enum):
    HARDLINK = "hardlink"
    SYMLINK_RELATIVE = "symlink_relative"
    SYMLINK_ABSOLUTE = "symlink_absolute"


class ItemStatus(str, Enum):
    UNMAPPED = "unmapped"
    STAGED = "staged"
    MAPPED = "mapped"
    IGNORED = "ignored"


class MappingStatus(str, Enum):
    PLANNED = "planned"
    APPLIED = "applied"
    BROKEN = "broken"
    CONFLICT = "conflict"


class Root(SQLModel, table=True):
    """A managed source or target root directory."""

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    path: str = Field(unique=True)
    root_type: RootType
    device_id: Optional[int] = None
    created_at: datetime = Field(default_factory=utcnow)


class Profile(SQLModel, table=True):
    """Binds a source root, target root, adapter, link mode, and naming template."""

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    source_root_id: int = Field(foreign_key="root.id")
    target_root_id: int = Field(foreign_key="root.id")
    adapter: str = Field(default="generic")
    link_mode: LinkMode = Field(default=LinkMode.HARDLINK)
    naming_template: str = Field(default="{ItemName}/{ItemRelativePath}")
    ignore_globs_json: str = Field(
        default='["*.nfo", "*.sfv", "*.torrent", "Sample/*"]'
    )
    created_at: datetime = Field(default_factory=utcnow)

    def get_ignore_globs(self) -> list[str]:
        return json.loads(self.ignore_globs_json)

    def set_ignore_globs(self, globs: list[str]) -> None:
        self.ignore_globs_json = json.dumps(globs)


class SourceItem(SQLModel, table=True):
    """Logical item discovered in a source root (a folder or standalone file)."""

    __table_args__ = (UniqueConstraint("profile_id", "relative_path"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    profile_id: int = Field(foreign_key="profile.id", index=True)
    name: str = Field(index=True)
    relative_path: str
    is_dir: bool
    status: ItemStatus = Field(default=ItemStatus.UNMAPPED, index=True)
    confidence: float = Field(default=0.0)
    metadata_json: str = Field(default="{}")
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    def get_metadata(self) -> dict[str, Any]:
        return json.loads(self.metadata_json)

    def set_metadata(self, data: dict[str, Any]) -> None:
        self.metadata_json = json.dumps(data)


class SourceFile(SQLModel, table=True):
    """Individual file inside a SourceItem, tracked by (device_id, inode)."""

    __table_args__ = (UniqueConstraint("item_id", "relative_path"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="sourceitem.id", index=True)
    relative_path: str
    item_relative_path: str
    device_id: int
    inode: int = Field(index=True)
    size: int
    mtime_ns: int
    included: bool = Field(default=True)


class TargetMapping(SQLModel, table=True):
    """Planned or applied link from a SourceFile to a target relative path."""

    id: Optional[int] = Field(default=None, primary_key=True)
    profile_id: int = Field(foreign_key="profile.id", index=True)
    source_file_id: int = Field(foreign_key="sourcefile.id", index=True)
    target_relative_path: str
    link_type: LinkMode
    status: MappingStatus = Field(default=MappingStatus.PLANNED, index=True)
    error_message: Optional[str] = None
    applied_at: Optional[datetime] = None


class Job(SQLModel, table=True):
    """Audit record for scan, plan, apply, rollback, and verify operations."""

    id: Optional[int] = Field(default=None, primary_key=True)
    job_type: str
    profile_id: Optional[int] = Field(default=None, foreign_key="profile.id")
    status: str = Field(default="completed")
    summary_json: str = Field(default="{}")
    created_at: datetime = Field(default_factory=utcnow)
