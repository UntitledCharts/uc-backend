import argparse
import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from app.database import resources as resources_db
from app.errors import ApiError
from app.resource_kinds import SLOTS, ResourceKind, check_file, engine_references, parse_settings
from app.services import resource_files
from app.services.storage import Storage
from app.settings import Constants
from scripts._common import (
    add_config_argument,
    add_constants_argument,
    connect,
    read_config,
    read_constants,
)

ROOT = Path(__file__).resolve().parent.parent / "resources"
NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# engines point at the other kinds, so those are read and uploaded first
ORDER: tuple[ResourceKind, ...] = ("skin", "particle", "effect", "engine")


class Manifest(BaseModel):
    """A folder's resource.json.

    Attributes:
        model_config: Refuses keys it doesn't know.
        title: Title.
        subtitle: Subtitle.
        author: Free-text credit, None for none.
        description: Description.
        settings: Kind-specific settings.
    """

    model_config = ConfigDict(extra="forbid")

    title: str
    subtitle: str = ""
    author: str | None = None
    description: str = ""
    settings: dict[str, Any] = {}


@dataclass
class LocalResource:
    """A resource read from the repo folder.

    Attributes:
        kind: Resource kind.
        name: Folder name, the Sonolus item name.
        manifest: Its resource.json, settings filled in.
        files: Contents keyed by item field.
        hashes: SHA-1 keyed by item field.
    """

    kind: ResourceKind
    name: str
    manifest: Manifest
    files: dict[str, bytes]
    hashes: dict[str, str]


def _fail(folder: Path, problem: str) -> SystemExit:
    """Build the exit for a folder the script refuses.

    Args:
        folder: Resource folder.
        problem: What's wrong.

    Returns:
        SystemExit: The exit to raise.
    """
    return SystemExit(f"{folder.relative_to(ROOT.parent)}: {problem}")


def read_folder(kind: ResourceKind, folder: Path, constants: Constants) -> LocalResource:
    """Read and check one resource folder.

    Args:
        kind: Resource kind.
        folder: The folder.
        constants: Validated constants.yml.

    Returns:
        LocalResource: The resource.
    """
    if not NAME.match(folder.name):
        raise _fail(folder, "names may only use letters, numbers, - and _ (64 at most)")
    try:
        manifest = Manifest.model_validate_json((folder / "resource.json").read_bytes())
        manifest.settings = parse_settings(kind, manifest.settings)
    except FileNotFoundError:
        raise _fail(folder, "resource.json is missing") from None
    except ValidationError as error:
        raise _fail(folder, f"resource.json is invalid: {error.error_count()} problem(s)") from None
    except ApiError as error:
        raise _fail(folder, f"settings are invalid ({error.code})") from None
    limits = constants.text.max_lengths
    if not manifest.title.strip():
        raise _fail(folder, "title is blank")
    for field, value in (
        ("resource_title", manifest.title),
        ("resource_subtitle", manifest.subtitle),
        ("resource_description", manifest.description),
        ("resource_author", manifest.author or ""),
    ):
        if len(value) > limits[field]:
            raise _fail(folder, f"{field} is longer than {limits[field]} characters")
    slots = SLOTS[kind]
    known = {slot.repo for slot in slots} | {"resource.json"}
    extra = sorted(path.name for path in folder.iterdir() if path.name not in known)
    if extra:
        raise _fail(folder, f"unexpected files: {', '.join(extra)}")
    files: dict[str, bytes] = {}
    for slot in slots:
        path = folder / slot.repo
        if not path.is_file():
            if slot.required:
                raise _fail(folder, f"{slot.repo} is missing")
            continue
        data = path.read_bytes()
        if len(data) > constants.resources.max_file_size:
            raise _fail(
                folder, f"{slot.repo} is larger than {constants.resources.max_file_size} bytes"
            )
        try:
            check_file(slot, data, constants.resources.max_decompressed_size)
        except ApiError as error:
            raise _fail(folder, f"{slot.repo} isn't valid {slot.format} ({error.code})") from None
        files[slot.name] = data
    hashes = {name: resource_files.sha1_hex(data) for name, data in files.items()}
    return LocalResource(kind, folder.name, manifest, files, hashes)


def read_repo(constants: Constants) -> list[LocalResource]:
    """Read every resource folder, refusing engines that point at resources the repo lacks.

    Args:
        constants: Validated constants.yml.

    Returns:
        list[LocalResource]: The resources, the kinds engines use first.
    """
    found: list[LocalResource] = []
    for kind in ORDER:
        base = ROOT / kind
        if base.is_dir():
            found += [
                read_folder(kind, folder, constants)
                for folder in sorted(base.iterdir())
                if folder.is_dir()
            ]
    names = {(item.kind, item.name) for item in found}
    for item in found:
        if item.kind != "engine":
            continue
        for kind, name in engine_references(item.manifest.settings):
            if (kind, name) not in names:
                raise _fail(
                    ROOT / item.kind / item.name,
                    f"settings point at {kind} {name!r}, which isn't here",
                )
    return found


def describe(item: LocalResource, row: resources_db.ResourceRow | None, version: int) -> list[str]:
    """List what uploading a resource would change.

    Args:
        item: The repo's resource.
        row: The stored one, None when new.
        version: Current Sonolus version of its kind.

    Returns:
        list[str]: Changed parts, empty when it's up to date.
    """
    if row is None:
        return ["new"]
    changes = [
        f"file {name}" for name, digest in item.hashes.items() if row.files.get(name) != digest
    ]
    changes += [f"file {name} removed" for name in row.files if name not in item.hashes]
    manifest = item.manifest
    for field, value in (
        ("title", manifest.title),
        ("subtitle", manifest.subtitle),
        ("author", manifest.author),
        ("description", manifest.description),
        ("settings", manifest.settings),
        ("version", version),
    ):
        if getattr(row, field) != value:
            changes.append(field)
    return changes


async def run(args: argparse.Namespace) -> None:
    """Upload the repo's resources as official ones.

    Args:
        args: Parsed command line.
    """
    config = read_config(args.config)
    constants = read_constants(args.constants)
    found = read_repo(constants)
    versions = constants.resources.versions.model_dump()
    connection = await connect(config.database)
    storage = Storage(config.storage)
    if args.apply:
        await storage.open()
    try:
        skipped: set[tuple[str, str]] = set()
        for item in found:
            row = await resources_db.get_resource(connection, item.kind, item.name)
            label = f"{item.kind} {item.name}"
            if row is not None and not row.official:
                skipped.add((item.kind, item.name))
                print(f"{label}: an account's resource already has this name, skipped")
                continue
            # engines come last, so every resource they use has been decided by now
            missing = (
                [
                    f"{kind} {name}"
                    for kind, name in engine_references(item.manifest.settings)
                    if (kind, name) in skipped
                ]
                if item.kind == "engine"
                else []
            )
            if missing:
                skipped.add((item.kind, item.name))
                print(f"{label}: uses skipped {', '.join(missing)}, skipped")
                continue
            changes = describe(item, row, versions[item.kind])
            print(f"{label}: {', '.join(changes) if changes else 'up to date'}")
            if not args.apply or not changes:
                continue
            prefix = resource_files.resource_prefix(item.kind, item.name, None, None)
            async with resources_db.holding_files(connection, item.kind, item.name):
                row = await resources_db.get_resource(connection, item.kind, item.name)
                if row is not None and not row.official:
                    skipped.add((item.kind, item.name))
                    print(f"{label}: an account's resource took this name meanwhile, skipped")
                    continue
                before = row.files if row else {}
                await resource_files.store(
                    storage,
                    prefix,
                    item.kind,
                    {
                        name: data
                        for name, data in item.files.items()
                        if before.get(name) != item.hashes[name]
                    },
                )
                manifest = item.manifest
                await resources_db.put_official(
                    connection,
                    item.kind,
                    item.name,
                    manifest.author,
                    versions[item.kind],
                    manifest.title,
                    manifest.subtitle,
                    manifest.description,
                    item.hashes,
                    manifest.settings,
                )
                await resource_files.discard_replaced(storage, prefix, before, item.hashes)
        local = {(item.kind, item.name) for item in found}
        records = await connection.fetch(
            "SELECT kind, name FROM resources WHERE official ORDER BY kind, name"
        )
        for record in records:
            if (record["kind"], record["name"]) not in local:
                print(
                    f"{record['kind']} {record['name']}: official but not in resources/, left alone"
                )
        if not args.apply:
            print("Dry run: nothing uploaded. Run again with --apply.")
        if skipped:
            raise SystemExit(f"{len(skipped)} resource(s) skipped, rename their folders")
    finally:
        await connection.close()
        if args.apply:
            await storage.close()


def main() -> None:
    """Parse the command line and upload the official resources."""
    parser = argparse.ArgumentParser(
        description=(
            "Upload resources/<kind>/<name>/ as official engines, skins, particles and effects. "
            "Existing official resources get the repo's files and metadata back. Dry run by default."
        )
    )
    add_config_argument(parser)
    add_constants_argument(parser)
    parser.add_argument("--apply", action="store_true", help="upload and write the database")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
