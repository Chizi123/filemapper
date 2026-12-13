"""Database engine and session helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from filemapper.config import get_default_db_path


def get_engine(db_path: Optional[Path] = None) -> Engine:
    """Create a SQLite engine and ensure tables exist."""
    resolved = (db_path or get_default_db_path()).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{resolved}", echo=False)
    SQLModel.metadata.create_all(engine)
    return engine


def get_session(db_path: Optional[Path] = None) -> Session:
    """Return a new SQLModel Session bound to the configured SQLite database."""
    return Session(get_engine(db_path))
