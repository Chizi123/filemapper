"""End-to-end CLI integration tests with JSON output."""

import json
import os
from pathlib import Path

from typer.testing import CliRunner

from filemapper.cli import app

runner = CliRunner()


def test_cli_full_agent_workflow(tmp_path: Path):
    db_path = tmp_path / "cli.db"
    src_dir = tmp_path / "downloads"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    book_dir = src_dir / "Dune_1965_Frank_Herbert"
    book_dir.mkdir()
    (book_dir / "01.mp3").write_bytes(b"chapter-1")
    (book_dir / "readme.nfo").write_text("nfo")

    def run_json(*args: str):
        res = runner.invoke(app, ["--db", str(db_path), *args, "--json"])
        assert res.exit_code == 0, f"Command failed: {args}\n{res.output}"
        return json.loads(res.stdout)

    # 1. Roots & Profile
    r_src = run_json("roots", "add", "dl", str(src_dir), "--type", "source")
    assert r_src["name"] == "dl"
    r_dst = run_json("roots", "add", "abs", str(dst_dir), "--type", "target")
    assert r_dst["name"] == "abs"

    prof = run_json(
        "profiles", "create", "audiobooks",
        "--source", "dl",
        "--target", "abs",
        "--template", "{Author}/{Title}/{Filename}",
    )
    assert prof["name"] == "audiobooks"

    # 2. Scan
    scan_res = run_json("scan", "audiobooks")
    assert scan_res["items_added"] == 1

    # 3. Filter unmapped items
    items = run_json("items", "list", "--profile", "audiobooks", "--status", "unmapped")
    assert len(items) == 1
    item_id = items[0]["id"]

    # 4. Update metadata and stage
    updated = run_json(
        "items", "update", str(item_id),
        "--meta", "Author=Frank Herbert",
        "--meta", "Title=Dune",
        "--status", "staged",
    )
    assert updated["status"] == "staged"
    assert updated["metadata"]["Author"] == "Frank Herbert"

    # 5. Dry-run plan
    plan = run_json("plan", str(item_id))
    assert len(plan["operations"]) == 1
    assert plan["operations"][0]["action"] == "HARDLINK"
    assert plan["operations"][0]["target_relative_path"] == "Frank Herbert/Dune/01.mp3"

    # 6. Apply all staged
    applied = run_json("apply", "--profile", "audiobooks", "--all-staged")
    assert applied["items_processed"] == 1
    assert applied["results"][0]["applied"] == 1

    target_file = dst_dir / "Frank Herbert/Dune/01.mp3"
    assert target_file.exists()
    assert os.stat(target_file).st_ino == os.stat(book_dir / "01.mp3").st_ino

    # 7. Verify
    ver = run_json("verify", "audiobooks")
    assert ver["healthy"] == 1
    assert ver["broken"] == 0

    # 8. Rollback
    rb = run_json("rollback", str(item_id))
    assert rb["unlinked"] == 1
    assert not target_file.exists()
    assert (book_dir / "01.mp3").exists()
