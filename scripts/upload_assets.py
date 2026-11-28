import argparse
import asyncio
import hashlib
import json
import mimetypes
from pathlib import Path

from app import public_assets
from app.services.storage import Storage
from scripts._common import add_config_argument, format_bytes, read_config

mimetypes.add_type("image/webp", ".webp")


def local_files() -> dict[str, Path]:
    """List the files in the assets folder.

    Returns:
        dict[str, Path]: Files keyed by their path inside the folder, with forward slashes.
    """
    root = public_assets.DIRECTORY
    if not root.is_dir():
        raise SystemExit(f"{root} doesn't exist")
    return {
        path.relative_to(root).as_posix(): path
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def content_type(path: Path) -> str:
    """Guess a file's MIME type.

    Args:
        path: File.

    Returns:
        str: The type, ``application/octet-stream`` when unknown.
    """
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def write_manifest(hashes: dict[str, str]) -> None:
    """Save the asset hashes to assets.json.

    Args:
        hashes: SHA-1 hex by path inside the assets folder.
    """
    text = json.dumps(dict(sorted(hashes.items())), indent=2) + "\n"
    public_assets.MANIFEST.write_text(text, encoding="utf-8")


def referenced_keys(hashes: dict[str, str]) -> set[str]:
    """List the storage keys a manifest points at.

    Args:
        hashes: SHA-1 hex by path inside the assets folder.

    Returns:
        set[str]: The keys.
    """
    return {public_assets.storage_key(path, digest) for path, digest in hashes.items()}


async def upload(storage: Storage, apply: bool) -> None:
    """Upload the assets under content keys and record their hashes in assets.json.

    Args:
        storage: Open storage client.
        apply: Upload and write assets.json instead of only showing the plan.
    """
    files = local_files()
    hashes = {path: hashlib.sha1(file.read_bytes()).hexdigest() for path, file in files.items()}
    current = public_assets.manifest()
    remote = set(await storage.list_keys(public_assets.STORAGE_PREFIX))
    missing = {
        public_assets.storage_key(path, digest): files[path]
        for path, digest in hashes.items()
        if public_assets.storage_key(path, digest) not in remote
    }
    changed = sorted(path for path, digest in hashes.items() if current.get(path) != digest)
    removed = sorted(set(current) - set(hashes))
    print(f"{len(files)} asset(s), {len(missing)} not in storage yet:")
    for key, path in missing.items():
        print(
            f"  {key}  {path.relative_to(public_assets.DIRECTORY).as_posix()}  {format_bytes(path.stat().st_size)}"
        )
    print(f"{public_assets.MANIFEST.name}: {len(changed)} changed, {len(removed)} removed")
    for path in changed:
        print(f"  {path}  {current.get(path, '(new)')} -> {hashes[path]}")
    for path in removed:
        print(f"  {path}  removed")
    stale = sorted(remote - referenced_keys(current)) if current else []
    print(
        f"{len(stale)} stored file(s) the current {public_assets.MANIFEST.name} doesn't use, deleted by --prune"
    )
    if not apply:
        print("\nDry run, nothing was changed. Re-run with --apply to upload.")
        return
    if missing:
        await storage.put_many(
            (key, path.read_bytes(), content_type(path)) for key, path in missing.items()
        )
    write_manifest(hashes)
    print(
        f"\nUploaded {len(missing)} file(s) and wrote {public_assets.MANIFEST.name}. Commit it and "
        "deploy the backend, then run --prune to delete what it no longer uses."
    )


async def prune(storage: Storage) -> None:
    """Delete stored assets that assets.json doesn't reference.

    Args:
        storage: Open storage client.
    """
    current = public_assets.manifest()
    if not current:
        raise SystemExit(f"{public_assets.MANIFEST.name} is missing or empty, refusing to delete")
    stale = sorted(
        set(await storage.list_keys(public_assets.STORAGE_PREFIX)) - referenced_keys(current)
    )
    for key in stale:
        print(f"  {key}")
    if stale:
        await storage.delete_keys(stale)
    print(f"Deleted {len(stale)} file(s) {public_assets.MANIFEST.name} doesn't use.")


async def run(args: argparse.Namespace) -> None:
    """Upload the assets folder to storage, or prune what assets.json no longer uses.

    Args:
        args: Parsed command line.
    """
    config = read_config(args.config)
    storage = Storage(config.storage)
    await storage.open()
    try:
        if args.prune:
            await prune(storage)
        else:
            await upload(storage, args.apply)
    finally:
        await storage.close()


def main() -> None:
    """Parse the command line and upload or prune the public assets."""
    parser = argparse.ArgumentParser(
        description=(
            "Upload everything in assets/ to storage under assets/<sha1>.<ext> and record the "
            "hashes in assets.json, which the backend serves from. Changed files get new keys, so "
            "caches never serve an old version. Dry run by default."
        )
    )
    add_config_argument(parser)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="upload and write assets.json")
    action.add_argument(
        "--prune",
        action="store_true",
        help="delete stored assets assets.json doesn't use; run after deploying the backend",
    )
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
