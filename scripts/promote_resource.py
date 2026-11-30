import argparse
import asyncio
import json
import shutil
import tempfile
from pathlib import Path

from app.database import resources as resources_db
from app.database.core import Connection
from app.resource_kinds import SLOTS, USER_KINDS, ResourceKind, default_settings
from app.services import resource_files
from app.services.storage import Storage
from scripts._common import add_config_argument, connect, read_config
from scripts.upload_resources import ROOT


async def run(args: argparse.Namespace) -> None:
    """Make an account's resource official, writing it into the repo folder too.

    Args:
        args: Parsed command line.
    """
    kind: ResourceKind = args.kind
    config = read_config(args.config)
    connection = await connect(config.database)
    storage = Storage(config.storage)
    try:
        async with resources_db.holding_files(connection, kind, args.name):
            await promote(args, kind, connection, storage)
    finally:
        await connection.close()
        await storage.close()


async def promote(
    args: argparse.Namespace,
    kind: ResourceKind,
    connection: Connection,
    storage: Storage,
) -> None:
    """Promote the resource while nothing else can change its files.

    Args:
        args: Parsed command line.
        kind: Resource kind.
        connection: Database connection holding the resource's files.
        storage: Object storage, opened here when applying.
    """
    row = await resources_db.get_resource(connection, kind, args.name)
    if row is None:
        raise SystemExit(f"no {kind} named {args.name!r}")
    if row.official:
        raise SystemExit(f"{kind} {args.name} is already official")
    folder = ROOT / kind / row.name
    if folder.exists():
        raise SystemExit(f"{folder.relative_to(ROOT.parent)} already exists")
    author = args.author if args.author is not None else f"{row.owner_username}#{row.owner_handle}"
    print(f"{kind} {row.name} ({row.title!r}) from {row.owner_username}#{row.owner_handle}")
    print(
        f"  credited as {author!r}, files moved to {resource_files.resource_prefix(kind, row.name, None, None)}"
    )
    print(f"  written to {folder.relative_to(ROOT.parent)}, commit it so upload_resources keeps it")
    if not args.apply:
        print("Dry run: nothing changed. Run again with --apply.")
        return
    await storage.open()
    source = resource_files.row_prefix(row)
    files: dict[str, bytes] = {}
    for name, digest in row.files.items():
        found = await storage.get(source + digest)
        if found is None:
            raise SystemExit(f"{name} ({digest}) is missing from storage, nothing changed")
        files[name] = found[0]
    settings = default_settings(kind)
    # the folder only appears once it's official, a failed run leaves nothing behind to retry around
    folder.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{row.name}-", dir=folder.parent))
    promoted = False
    try:
        for slot in SLOTS[kind]:
            if slot.name in files:
                (staging / slot.repo).write_bytes(files[slot.name])
        manifest = {
            "title": row.title,
            "subtitle": row.subtitle,
            "author": author or None,
            "description": row.description,
            "settings": settings,
        }
        (staging / "resource.json").write_text(
            json.dumps(manifest, indent=4, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        target = resource_files.resource_prefix(kind, row.name, None, None)
        await resource_files.store(storage, target, kind, files)
        await resources_db.make_official(connection, row.id, author or None, settings)
        promoted = True
        try:
            staging.rename(folder)
        except OSError as error:
            # it's official already, so the finished export is kept for moving by hand
            raise SystemExit(
                f"{kind} {row.name} is official, but moving {staging} to {folder} failed ({error}): "
                "move it there yourself and commit it"
            ) from error
    finally:
        if not promoted and staging.exists():
            shutil.rmtree(staging)
    await storage.discard_prefix(source)
    print("Done.")


def main() -> None:
    """Parse the command line and promote the resource."""
    parser = argparse.ArgumentParser(
        description=(
            "Make an account's skin, particle or effect official: its files move to "
            "resources/official, it loses its owner, and it's written into resources/<kind>/<name>/ "
            "for upload_resources. Dry run by default."
        )
    )
    add_config_argument(parser)
    parser.add_argument("kind", choices=sorted(USER_KINDS))
    parser.add_argument("name")
    parser.add_argument(
        "--author", help="free-text credit, default the owner as username#handle; empty for none"
    )
    parser.add_argument(
        "--apply", action="store_true", help="move the files and write the database"
    )
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
