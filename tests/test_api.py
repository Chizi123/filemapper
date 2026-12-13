"""Integration tests for the FastAPI server and Web UI endpoints."""

import os
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import Session

from filemapper.db import get_engine
from filemapper.models import Profile, Root, RootType
from filemapper.server import create_app


def test_api_end_to_end(tmp_path: Path):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()

    book = src_dir / "Andy Weir - Project Hail Mary (2021) [M4B]"
    book.mkdir()
    (book / "book.m4b").write_bytes(b"audio-bytes")

    db_path = tmp_path / "api.db"
    engine = get_engine(db_path)
    with Session(engine) as session:
        r_src = Root(name="src", path=str(src_dir), root_type=RootType.SOURCE, device_id=os.stat(src_dir).st_dev)
        r_dst = Root(name="dst", path=str(dst_dir), root_type=RootType.TARGET, device_id=os.stat(dst_dir).st_dev)
        session.add(r_src)
        session.add(r_dst)
        session.commit()
        session.refresh(r_src)
        session.refresh(r_dst)

        prof = Profile(
            name="audiobooks",
            source_root_id=r_src.id,  # type: ignore[arg-type]
            target_root_id=r_dst.id,  # type: ignore[arg-type]
            adapter="audiobook",
            naming_template="{Author}/{Title} ({Year})/{Filename}",
        )
        session.add(prof)
        session.commit()

    client = TestClient(create_app(db_path=db_path))

    # Health & Web UI root
    assert client.get("/api/health").json() == {"status": "ok"}
    html_res = client.get("/")
    assert html_res.status_code == 200
    assert "FileMapper" in html_res.text

    # Scan via API
    scan_res = client.post("/api/profiles/audiobooks/scan")
    assert scan_res.status_code == 200
    assert scan_res.json()["items_added"] == 1

    # List items
    items = client.get("/api/items?profile=audiobooks").json()
    assert len(items) == 1
    item_id = items[0]["id"]
    assert items[0]["metadata"]["Author"] == "Andy Weir"

    # Update metadata via PATCH
    patch_res = client.patch(
        f"/api/items/{item_id}",
        json={"metadata": {"Author": "Weir, Andy", "Title": "Project Hail Mary", "Year": "2021"}},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["metadata"]["Author"] == "Weir, Andy"

    # Plan, Apply, Verify, Rollback
    plan = client.get(f"/api/items/{item_id}/plan").json()
    assert plan["operations"][0]["target_relative_path"] == "Weir, Andy/Project Hail Mary (2021)/book.m4b"

    applied = client.post(f"/api/items/{item_id}/apply").json()
    assert applied["applied"] == 1
    assert (dst_dir / "Weir, Andy/Project Hail Mary (2021)/book.m4b").exists()

    ver = client.post("/api/profiles/audiobooks/verify").json()
    assert ver["healthy"] == 1

    rb = client.post(f"/api/items/{item_id}/rollback").json()
    assert rb["unlinked"] == 1
    assert not (dst_dir / "Weir, Andy/Project Hail Mary (2021)/book.m4b").exists()
