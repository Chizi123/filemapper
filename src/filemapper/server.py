"""FastAPI server and REST API for FileMapper."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlmodel import Session, select

from filemapper.db import get_engine
from filemapper.linker import apply_item, plan_item, rollback_item, verify_profile
from filemapper.lookup import search_openlibrary
from filemapper.models import (
    ItemStatus,
    LinkMode,
    Profile,
    Root,
    SourceFile,
    SourceItem,
    utcnow,
)
from filemapper.scanner import scan_profile, split_item

STATIC_DIR = Path(__file__).parent / "static"


class ItemUpdatePayload(BaseModel):
    status: Optional[ItemStatus] = None
    confidence: Optional[float] = None
    metadata: Optional[dict[str, Any]] = None


class FileTogglePayload(BaseModel):
    included: bool


def create_app(db_path: Optional[Path] = None) -> FastAPI:
    """Create a FastAPI application bound to the given SQLite database."""
    engine = get_engine(db_path)
    app = FastAPI(title="FileMapper", version="0.1.0")

    def _get_session() -> Session:
        return Session(engine)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/roots")
    def list_roots() -> list[dict[str, Any]]:
        with _get_session() as session:
            roots = session.exec(select(Root).order_by(Root.id)).all()
            return [r.model_dump() for r in roots]

    @app.get("/api/profiles")
    def list_profiles() -> list[dict[str, Any]]:
        with _get_session() as session:
            profiles = session.exec(select(Profile).order_by(Profile.id)).all()
            return [{**p.model_dump(), "ignore_globs": p.get_ignore_globs()} for p in profiles]

    @app.post("/api/profiles/{profile_name}/scan")
    def api_scan(profile_name: str) -> dict[str, Any]:
        with _get_session() as session:
            prof = session.exec(select(Profile).where(Profile.name == profile_name)).first()
            if prof is None:
                raise HTTPException(status_code=404, detail=f"Profile '{profile_name}' not found")
            return scan_profile(session, prof).to_dict()

    @app.post("/api/profiles/{profile_name}/verify")
    def api_verify(profile_name: str) -> dict[str, Any]:
        with _get_session() as session:
            prof = session.exec(select(Profile).where(Profile.name == profile_name)).first()
            if prof is None:
                raise HTTPException(status_code=404, detail=f"Profile '{profile_name}' not found")
            return verify_profile(session, prof)

    @app.get("/api/items")
    def list_items(
        profile: Optional[str] = Query(default=None),
        status: Optional[ItemStatus] = Query(default=None),
        search: Optional[str] = Query(default=None),
        min_confidence: Optional[float] = Query(default=None),
        max_confidence: Optional[float] = Query(default=None),
    ) -> list[dict[str, Any]]:
        with _get_session() as session:
            stmt = select(SourceItem)
            if profile:
                prof = session.exec(select(Profile).where(Profile.name == profile)).first()
                if prof is None:
                    raise HTTPException(status_code=404, detail=f"Profile '{profile}' not found")
                stmt = stmt.where(SourceItem.profile_id == prof.id)
            if status:
                stmt = stmt.where(SourceItem.status == status)
            if min_confidence is not None:
                stmt = stmt.where(SourceItem.confidence >= min_confidence)
            if max_confidence is not None:
                stmt = stmt.where(SourceItem.confidence <= max_confidence)

            items = session.exec(stmt.order_by(SourceItem.id)).all()
            if search:
                needle = search.lower()
                items = [i for i in items if needle in i.name.lower()]

            return [{**i.model_dump(), "metadata": i.get_metadata()} for i in items]

    @app.get("/api/items/{item_id}")
    def get_item(item_id: int) -> dict[str, Any]:
        with _get_session() as session:
            item = session.get(SourceItem, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Item {item_id} not found")
            files = session.exec(
                select(SourceFile).where(SourceFile.item_id == item.id).order_by(SourceFile.relative_path)
            ).all()
            return {
                **item.model_dump(),
                "metadata": item.get_metadata(),
                "files": [f.model_dump() for f in files],
            }

    @app.patch("/api/items/{item_id}")
    def update_item(item_id: int, payload: ItemUpdatePayload) -> dict[str, Any]:
        with _get_session() as session:
            item = session.get(SourceItem, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Item {item_id} not found")
            if payload.status is not None:
                item.status = payload.status
            if payload.confidence is not None:
                item.confidence = payload.confidence
            if payload.metadata is not None:
                item.set_metadata(payload.metadata)
            item.updated_at = utcnow()
            session.add(item)
            session.commit()
            session.refresh(item)
            return {**item.model_dump(), "metadata": item.get_metadata()}

    @app.patch("/api/items/{item_id}/files/{file_id}")
    def toggle_file(item_id: int, file_id: int, payload: FileTogglePayload) -> dict[str, Any]:
        with _get_session() as session:
            sf = session.get(SourceFile, file_id)
            if sf is None or sf.item_id != item_id:
                raise HTTPException(status_code=404, detail="Source file not found")
            sf.included = payload.included
            session.add(sf)
            session.commit()
            session.refresh(sf)
            return sf.model_dump()

    @app.get("/api/items/{item_id}/plan")
    def api_plan_item(
        item_id: int,
        link_mode: Optional[LinkMode] = Query(default=None),
    ) -> dict[str, Any]:
        with _get_session() as session:
            item = session.get(SourceItem, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Item {item_id} not found")
            prof = session.get(Profile, item.profile_id)
            if prof is None:
                raise HTTPException(status_code=404, detail="Profile not found")
            ops = plan_item(session, prof, item, link_mode=link_mode, persist=False)
            return {"item_id": item.id, "operations": [op.to_dict() for op in ops]}

    @app.post("/api/items/{item_id}/apply")
    def api_apply_item(
        item_id: int,
        link_mode: Optional[LinkMode] = Query(default=None),
    ) -> dict[str, Any]:
        with _get_session() as session:
            item = session.get(SourceItem, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Item {item_id} not found")
            prof = session.get(Profile, item.profile_id)
            if prof is None:
                raise HTTPException(status_code=404, detail="Profile not found")
            return apply_item(session, prof, item, link_mode=link_mode)

    @app.post("/api/items/{item_id}/rollback")
    def api_rollback_item(item_id: int) -> dict[str, Any]:
        with _get_session() as session:
            item = session.get(SourceItem, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Item {item_id} not found")
            prof = session.get(Profile, item.profile_id)
            if prof is None:
                raise HTTPException(status_code=404, detail="Profile not found")
            return rollback_item(session, prof, item)

    @app.post("/api/items/{item_id}/split")
    def api_split_item(item_id: int) -> list[dict[str, Any]]:
        with _get_session() as session:
            item = session.get(SourceItem, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Item {item_id} not found")
            prof = session.get(Profile, item.profile_id)
            if prof is None:
                raise HTTPException(status_code=404, detail="Profile not found")
            try:
                children = split_item(session, prof, item)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return [{**c.model_dump(), "metadata": c.get_metadata()} for c in children]

    @app.get("/api/items/{item_id}/lookup")
    def api_lookup_item(
        item_id: int,
        q: Optional[str] = Query(default=None),
    ) -> list[dict[str, Any]]:
        with _get_session() as session:
            item = session.get(SourceItem, item_id)
            if item is None:
                raise HTTPException(status_code=404, detail=f"Item {item_id} not found")
            meta = item.get_metadata()
            query = q or f"{meta.get('Title', item.name)} {meta.get('Author', '')}".strip()
            try:
                return search_openlibrary(query)
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"OpenLibrary lookup failed: {exc}") from exc

    return app
