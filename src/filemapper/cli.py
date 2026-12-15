"""Typer CLI for FileMapper (human-friendly tables + agent-friendly --json)."""

from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
from typing import Annotated, Any, Optional

import typer
from rich.console import Console
from rich.table import Table
from sqlmodel import Session, select

from filemapper.db import get_session
from filemapper.linker import (
    apply_item,
    plan_item,
    prune_stale_links,
    relink_changed_items,
    rollback_item,
    verify_profile,
)
from filemapper.lookup import search_openlibrary
from filemapper.models import (
    ItemStatus,
    LinkMode,
    Profile,
    Root,
    RootType,
    SourceFile,
    SourceItem,
    utcnow,
)
from filemapper.scanner import refresh_profile_metadata, scan_profile, split_item

app = typer.Typer(help="FileMapper: zero-copy file organization via hardlinks and symlinks.")
roots_app = typer.Typer(help="Manage source and target root directories.")
profiles_app = typer.Typer(help="Manage mapping profiles.")
items_app = typer.Typer(help="Inspect, filter, and update discovered source items.")

app.add_typer(roots_app, name="roots")
app.add_typer(profiles_app, name="profiles")
app.add_typer(items_app, name="items")

console = Console()
err_console = Console(stderr=True)

_STATE: dict[str, Optional[Path]] = {"db_path": None}


@app.callback()
def main(
    db: Annotated[
        Optional[Path],
        typer.Option("--db", help="Path to SQLite database (defaults to FILEMAPPER_DB or XDG data dir)."),
    ] = None,
) -> None:
    """Configure global CLI options."""
    _STATE["db_path"] = db


def _session() -> Session:
    return get_session(_STATE["db_path"])


def _emit_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, default=str))


def _fail(message: str, as_json: bool = False, code: int = 1) -> None:
    if as_json:
        _emit_json({"error": message})
    else:
        err_console.print(f"[red]Error:[/red] {message}")
    raise typer.Exit(code=code)


def _get_profile_or_fail(session: Session, name: str, as_json: bool) -> Profile:
    profile = session.exec(select(Profile).where(Profile.name == name)).first()
    if profile is None:
        _fail(f"Profile '{name}' not found", as_json=as_json)
    return profile  # type: ignore[return-value]


def _get_item_or_fail(session: Session, item_id: int, as_json: bool) -> SourceItem:
    item = session.get(SourceItem, item_id)
    if item is None:
        _fail(f"Item {item_id} not found", as_json=as_json)
    return item  # type: ignore[return-value]


# --- roots ---


@roots_app.command("add")
def roots_add(
    name: str = typer.Argument(..., help="Unique name for this root."),
    path: Path = typer.Argument(..., help="Directory path on disk."),
    root_type: RootType = typer.Option(..., "--type", "-t", help="Root type: source or target."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Register a source or target root directory."""
    resolved = path.expanduser().resolve()
    if root_type == RootType.SOURCE and not resolved.is_dir():
        _fail(f"Source directory does not exist: {resolved}", as_json=as_json)
    if root_type == RootType.TARGET and not resolved.exists():
        resolved.mkdir(parents=True, exist_ok=True)

    dev_id = os.stat(resolved).st_dev if resolved.exists() else None
    with _session() as session:
        existing = session.exec(
            select(Root).where((Root.name == name) | (Root.path == str(resolved)))
        ).first()
        if existing is not None:
            _fail(f"Root already exists with name '{existing.name}' or path '{existing.path}'", as_json=as_json)

        root = Root(name=name, path=str(resolved), root_type=root_type, device_id=dev_id)
        session.add(root)
        session.commit()
        session.refresh(root)

        data = root.model_dump()
        if as_json:
            _emit_json(data)
        else:
            console.print(f"[green]Added {root_type.value} root[/green] '{root.name}' -> {root.path} (dev={dev_id})")


@roots_app.command("list")
def roots_list(
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List all registered roots."""
    with _session() as session:
        roots = session.exec(select(Root).order_by(Root.id)).all()
        if as_json:
            _emit_json([r.model_dump() for r in roots])
            return

        table = Table(title="Roots")
        table.add_column("ID", style="cyan")
        table.add_column("Name")
        table.add_column("Type")
        table.add_column("Device ID")
        table.add_column("Path")
        for r in roots:
            table.add_row(str(r.id), r.name, r.root_type.value, str(r.device_id), r.path)
        console.print(table)


# --- profiles ---


@profiles_app.command("create")
def profiles_create(
    name: str = typer.Argument(..., help="Unique profile name."),
    source: str = typer.Option(..., "--source", "-s", help="Source root name."),
    target: str = typer.Option(..., "--target", "-t", help="Target root name."),
    adapter: str = typer.Option("generic", "--adapter", "-a", help="Metadata adapter: generic or audiobook."),
    link_mode: LinkMode = typer.Option(LinkMode.HARDLINK, "--link-mode", help="Linking strategy."),
    template: str = typer.Option("{ItemName}/{ItemRelativePath}", "--template", help="Target path template."),
    ignore: Optional[list[str]] = typer.Option(None, "--ignore", help="Ignore glob pattern (repeatable)."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Create a mapping profile binding a source root and target root."""
    with _session() as session:
        if session.exec(select(Profile).where(Profile.name == name)).first():
            _fail(f"Profile '{name}' already exists", as_json=as_json)

        src_root = session.exec(select(Root).where(Root.name == source)).first()
        dst_root = session.exec(select(Root).where(Root.name == target)).first()
        if src_root is None or src_root.root_type != RootType.SOURCE:
            _fail(f"Source root '{source}' not found", as_json=as_json)
        if dst_root is None or dst_root.root_type != RootType.TARGET:
            _fail(f"Target root '{target}' not found", as_json=as_json)

        profile = Profile(
            name=name,
            source_root_id=src_root.id,  # type: ignore[arg-type]
            target_root_id=dst_root.id,  # type: ignore[arg-type]
            adapter=adapter,
            link_mode=link_mode,
            naming_template=template,
        )
        if ignore is not None:
            profile.set_ignore_globs(ignore)

        session.add(profile)
        session.commit()
        session.refresh(profile)

        data = profile.model_dump()
        data["ignore_globs"] = profile.get_ignore_globs()
        if as_json:
            _emit_json(data)
        else:
            console.print(
                f"[green]Created profile[/green] '{profile.name}' ({source} -> {target}, mode={link_mode.value})"
            )


@profiles_app.command("list")
def profiles_list(
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List all profiles."""
    with _session() as session:
        profiles = session.exec(select(Profile).order_by(Profile.id)).all()
        if as_json:
            _emit_json([{**p.model_dump(), "ignore_globs": p.get_ignore_globs()} for p in profiles])
            return

        table = Table(title="Profiles")
        table.add_column("ID", style="cyan")
        table.add_column("Name")
        table.add_column("Link Mode")
        table.add_column("Template")
        for p in profiles:
            table.add_row(str(p.id), p.name, p.link_mode.value, p.naming_template)
        console.print(table)


# --- scan ---


@app.command("scan")
def scan_cmd(
    profile_name: str = typer.Argument(..., help="Profile name to scan."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Scan a profile's source root for items and files."""
    with _session() as session:
        profile = _get_profile_or_fail(session, profile_name, as_json)
        res = scan_profile(session, profile)
        if as_json:
            _emit_json(res.to_dict())
        else:
            console.print(
                f"[green]Scan complete[/green] for '{res.profile}': "
                f"+{res.items_added} items, {res.items_updated} updated, "
                f"+{res.files_added} files, {res.files_missing} missing."
            )


# --- items ---


@items_app.command("list")
def items_list(
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Filter by profile name."),
    status: Optional[ItemStatus] = typer.Option(None, "--status", "-s", help="Filter by item status."),
    search: Optional[str] = typer.Option(None, "--search", "-q", help="Case-insensitive substring match on name."),
    min_confidence: Optional[float] = typer.Option(None, "--min-confidence", help="Minimum confidence score."),
    max_confidence: Optional[float] = typer.Option(None, "--max-confidence", help="Maximum confidence score."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List and filter source items."""
    with _session() as session:
        stmt = select(SourceItem)
        if profile is not None:
            prof = _get_profile_or_fail(session, profile, as_json)
            stmt = stmt.where(SourceItem.profile_id == prof.id)
        if status is not None:
            stmt = stmt.where(SourceItem.status == status)
        if min_confidence is not None:
            stmt = stmt.where(SourceItem.confidence >= min_confidence)
        if max_confidence is not None:
            stmt = stmt.where(SourceItem.confidence <= max_confidence)

        items = session.exec(stmt.order_by(SourceItem.id)).all()
        if search:
            needle = search.lower()
            items = [i for i in items if needle in i.name.lower()]

        if as_json:
            _emit_json([{**i.model_dump(), "metadata": i.get_metadata()} for i in items])
            return

        table = Table(title="Source Items")
        table.add_column("ID", style="cyan")
        table.add_column("Name")
        table.add_column("Status")
        table.add_column("Conf")
        table.add_column("Type")
        for i in items:
            table.add_row(
                str(i.id),
                i.name,
                i.status.value,
                f"{i.confidence:.2f}",
                "dir" if i.is_dir else "file",
            )
        console.print(table)


@items_app.command("show")
def items_show(
    item_id: int = typer.Argument(..., help="SourceItem ID."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show full details and files for a source item."""
    with _session() as session:
        item = _get_item_or_fail(session, item_id, as_json)
        files = session.exec(
            select(SourceFile).where(SourceFile.item_id == item.id).order_by(SourceFile.relative_path)
        ).all()
        data = {
            **item.model_dump(),
            "metadata": item.get_metadata(),
            "files": [f.model_dump() for f in files],
        }
        if as_json:
            _emit_json(data)
            return

        console.print(f"[bold]Item {item.id}:[/bold] {item.name} ({item.status.value})")
        console.print(f"Metadata: {item.get_metadata()}")
        table = Table(title="Files")
        table.add_column("ID", style="cyan")
        table.add_column("Included")
        table.add_column("Size")
        table.add_column("Inode")
        table.add_column("Relative Path")
        for f in files:
            table.add_row(str(f.id), "yes" if f.included else "no", str(f.size), str(f.inode), f.item_relative_path)
        console.print(table)


@items_app.command("update")
def items_update(
    item_id: int = typer.Argument(..., help="SourceItem ID."),
    status: Optional[ItemStatus] = typer.Option(None, "--status", help="Set item status."),
    confidence: Optional[float] = typer.Option(None, "--confidence", help="Set confidence score."),
    meta: Optional[list[str]] = typer.Option(None, "--meta", help="Set metadata KEY=VALUE (repeatable)."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Update an item's status, confidence, or metadata fields."""
    with _session() as session:
        item = _get_item_or_fail(session, item_id, as_json)
        if status is not None:
            item.status = status
        if confidence is not None:
            item.confidence = confidence
        if meta:
            current = item.get_metadata()
            for pair in meta:
                if "=" not in pair:
                    _fail(f"Invalid --meta format '{pair}'; expected KEY=VALUE", as_json=as_json)
                k, v = pair.split("=", 1)
                current[k.strip()] = v.strip()
            item.set_metadata(current)

        item.updated_at = utcnow()
        session.add(item)
        session.commit()
        session.refresh(item)

        data = {**item.model_dump(), "metadata": item.get_metadata()}
        if as_json:
            _emit_json(data)
        else:
            console.print(f"[green]Updated item {item.id}[/green]: status={item.status.value}, meta={item.get_metadata()}")


@items_app.command("files")
def items_files(
    item_id: int = typer.Argument(..., help="SourceItem ID."),
    include: Optional[list[str]] = typer.Option(None, "--include", help="Include files matching glob."),
    exclude: Optional[list[str]] = typer.Option(None, "--exclude", help="Exclude files matching glob."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Include or exclude files within a source item by glob pattern."""
    with _session() as session:
        item = _get_item_or_fail(session, item_id, as_json)
        files = session.exec(select(SourceFile).where(SourceFile.item_id == item.id)).all()

        changed = 0
        for sf in files:
            name = Path(sf.item_relative_path).name
            if include and any(fnmatch.fnmatch(name, g) or fnmatch.fnmatch(sf.item_relative_path, g) for g in include):
                if not sf.included:
                    sf.included = True
                    changed += 1
            if exclude and any(fnmatch.fnmatch(name, g) or fnmatch.fnmatch(sf.item_relative_path, g) for g in exclude):
                if sf.included:
                    sf.included = False
                    changed += 1
            session.add(sf)

        session.commit()
        data = {"item_id": item.id, "updated_files": changed, "files": [f.model_dump() for f in files]}
        if as_json:
            _emit_json(data)
        else:
            console.print(f"[green]Updated {changed} file(s)[/green] for item {item.id}.")


@items_app.command("split")
def items_split(
    item_id: int = typer.Argument(..., help="Directory SourceItem ID to split into child items."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Split a collection folder item into individual items for each child entry."""
    with _session() as session:
        item = _get_item_or_fail(session, item_id, as_json)
        prof = session.get(Profile, item.profile_id)
        if prof is None:
            _fail(f"Profile {item.profile_id} not found", as_json=as_json)
        try:
            children = split_item(session, prof, item)  # type: ignore[arg-type]
        except ValueError as exc:
            _fail(str(exc), as_json=as_json)
            return

        if as_json:
            _emit_json([{**c.model_dump(), "metadata": c.get_metadata()} for c in children])
        else:
            console.print(f"[green]Split into {len(children)} item(s)[/green].")


@items_app.command("lookup")
def items_lookup(
    item_id: int = typer.Argument(..., help="SourceItem ID to search on OpenLibrary."),
    query: Optional[str] = typer.Option(None, "--query", "-q", help="Custom search query."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Search OpenLibrary for book metadata candidates."""
    with _session() as session:
        item = _get_item_or_fail(session, item_id, as_json)
        meta = item.get_metadata()
        q = query or f"{meta.get('Title', item.name)} {meta.get('Author', '')}".strip()
        results = search_openlibrary(q)
        if as_json:
            _emit_json({"item_id": item.id, "query": q, "results": results})
            return

        table = Table(title=f"OpenLibrary Matches for '{q}'")
        table.add_column("Title")
        table.add_column("Author")
        table.add_column("Year")
        for r in results:
            table.add_row(str(r.get("title") or ""), str(r.get("author") or ""), str(r.get("year") or ""))
        console.print(table)


# --- plan / apply / rollback / verify ---


@app.command("plan")
def plan_cmd(
    item_id: int = typer.Argument(..., help="SourceItem ID to preview."),
    link_mode: Optional[LinkMode] = typer.Option(None, "--link-mode", help="Override profile link mode."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Preview filesystem link operations for an item (dry-run)."""
    with _session() as session:
        item = _get_item_or_fail(session, item_id, as_json)
        profile = session.get(Profile, item.profile_id)
        if profile is None:
            _fail(f"Profile {item.profile_id} not found", as_json=as_json)
        ops = plan_item(session, profile, item, link_mode=link_mode, persist=False)  # type: ignore[arg-type]

        if as_json:
            _emit_json({"item_id": item.id, "operations": [op.to_dict() for op in ops]})
            return

        table = Table(title=f"Dry-Run Plan for Item {item.id} ({item.name})")
        table.add_column("Action")
        table.add_column("Target Relative Path")
        table.add_column("Reason")
        for op in ops:
            table.add_row(op.action, op.target_relative_path, op.reason or "")
        console.print(table)


@app.command("apply")
def apply_cmd(
    item_id: Optional[int] = typer.Argument(None, help="SourceItem ID to apply."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Profile name (with --all-staged)."),
    all_staged: bool = typer.Option(False, "--all-staged", help="Apply all staged items in the profile."),
    link_mode: Optional[LinkMode] = typer.Option(None, "--link-mode", help="Override profile link mode."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Apply link operations for a single item or all staged items in a profile."""
    with _session() as session:
        if item_id is not None:
            item = _get_item_or_fail(session, item_id, as_json)
            prof = session.get(Profile, item.profile_id)
            if prof is None:
                _fail(f"Profile {item.profile_id} not found", as_json=as_json)
            res = apply_item(session, prof, item, link_mode=link_mode)  # type: ignore[arg-type]
            if as_json:
                _emit_json(res)
            else:
                console.print(
                    f"[green]Applied item {item.id}[/green]: "
                    f"applied={res['applied']}, skipped={res['skipped']}, conflicts={res['conflicts']}"
                )
            return

        if all_staged and profile:
            prof = _get_profile_or_fail(session, profile, as_json)
            items = session.exec(
                select(SourceItem).where(
                    SourceItem.profile_id == prof.id,
                    SourceItem.status == ItemStatus.STAGED,
                )
            ).all()
            results = [apply_item(session, prof, it, link_mode=link_mode) for it in items]
            if as_json:
                _emit_json({"profile": prof.name, "items_processed": len(results), "results": results})
            else:
                console.print(f"[green]Processed {len(results)} staged item(s)[/green] for '{prof.name}'.")
            return

        _fail("Provide either <item_id> or both --profile and --all-staged.", as_json=as_json)


@app.command("rollback")
def rollback_cmd(
    item_id: int = typer.Argument(..., help="SourceItem ID to unlink from target."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Remove applied target links for an item and prune empty target directories."""
    with _session() as session:
        item = _get_item_or_fail(session, item_id, as_json)
        prof = session.get(Profile, item.profile_id)
        if prof is None:
            _fail(f"Profile {item.profile_id} not found", as_json=as_json)
        res = rollback_item(session, prof, item)  # type: ignore[arg-type]
        if as_json:
            _emit_json(res)
        else:
            console.print(
                f"[yellow]Rolled back item {item.id}[/yellow]: "
                f"unlinked={res['unlinked']}, pruned_dirs={res['pruned_dirs']}"
            )


@app.command("verify")
def verify_cmd(
    profile_name: str = typer.Argument(..., help="Profile name to verify."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Verify all applied mappings for a profile."""
    with _session() as session:
        prof = _get_profile_or_fail(session, profile_name, as_json)
        res = verify_profile(session, prof)
        if as_json:
            _emit_json(res)
        else:
            console.print(
                f"[bold]Verify '{res['profile']}':[/bold] healthy={res['healthy']}, broken={res['broken']}"
            )


@app.command("refresh")
def refresh_cmd(
    profile_name: str = typer.Argument(..., help="Profile name to refresh."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report metadata changes without saving."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Re-extract metadata for all items, merging conservatively (repairs known-bad values, preserves curated ones)."""
    with _session() as session:
        prof = _get_profile_or_fail(session, profile_name, as_json)
        res = refresh_profile_metadata(session, prof, dry_run=dry_run)
        if as_json:
            _emit_json(res)
        else:
            verb = "Would refresh" if dry_run else "Refreshed"
            console.print(
                f"[bold]{verb} '{res['profile']}':[/bold] checked={res['checked']}, "
                f"changed={res['changed']}, skipped_missing={res['skipped_missing']}"
            )


@app.command("remap")
def remap_cmd(
    profile_name: str = typer.Argument(..., help="Profile name to relink."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report items that would be relinked without touching disk."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Rollback+reapply MAPPED items whose target paths changed (e.g. after metadata fixes)."""
    with _session() as session:
        prof = _get_profile_or_fail(session, profile_name, as_json)
        res = relink_changed_items(session, prof, dry_run=dry_run)
        if as_json:
            _emit_json(res)
        else:
            verb = "Would relink" if dry_run else "Relinked"
            console.print(
                f"[bold]{verb} '{res['profile']}':[/bold] checked={res['checked']}, "
                f"unchanged={res['unchanged']}, relinked={res['relinked']}, conflicts={res['conflicts']}"
            )


@app.command("prune")
def prune_cmd(
    profile_name: str = typer.Argument(..., help="Profile name to prune stale target links from."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report stale links without removing anything."),
    as_json: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Remove files/symlinks under the target root that no APPLIED mapping tracks."""
    with _session() as session:
        prof = _get_profile_or_fail(session, profile_name, as_json)
        res = prune_stale_links(session, prof, dry_run=dry_run)
        if as_json:
            _emit_json(res)
        else:
            verb = "Would prune" if dry_run else "Pruned"
            removed_shown = len(res["stale_links"]) if dry_run else res["removed"]
            console.print(
                f"[bold]{verb} '{res['profile']}':[/bold] kept={res['kept_files']}, "
                f"removed={removed_shown}, pruned_dirs={res['pruned_dirs']}, errors={len(res['errors'])}"
            )
            for rel in res["stale_links"][:20]:
                console.print(f"  [yellow]{'would remove' if dry_run else 'removed'}[/yellow] {rel}")
            if len(res["stale_links"]) > 20:
                console.print(f"  ... and {len(res['stale_links']) - 20} more (use --json for the full list)")
            for err in res["errors"]:
                err_console.print(f"[red]error[/red] {err.get('path', '')}: {err.get('error', '')}")


@app.command("serve")
def serve_cmd(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host address."),
    port: int = typer.Option(8420, "--port", help="Bind port."),
) -> None:
    """Start the FastAPI + Web UI server."""
    import uvicorn

    from filemapper.server import create_app

    fastapi_app = create_app(db_path=_STATE["db_path"])
    uvicorn.run(fastapi_app, host=host, port=port)
