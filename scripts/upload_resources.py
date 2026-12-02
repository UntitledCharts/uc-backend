import argparse
import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from app.database import resources as resources_db
from app.database.core import Connection, transaction
from app.errors import ApiError
from app.resource_kinds import (
    BUILTIN_BACKGROUND,
    SLOTS,
    ResourceKind,
    check_file,
    engine_references,
    parse_settings,
)
from app.resource_text import pack_localized_text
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
ORDER: tuple[ResourceKind, ...] = ("skin", "particle", "effect", "background", "engine")
ENGINE_DASHBOARD_SETTINGS = {
    "skin",
    "skin_locales",
    "effect",
    "particle",
    "background",
    "is_default",
}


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
    if kind == "background" and folder.name in {BUILTIN_BACKGROUND, "configured"}:
        raise _fail(folder, "this name is reserved for the built-in background")
    try:
        manifest = Manifest.model_validate_json((folder / "resource.json").read_bytes())
        manifest.settings = parse_settings(kind, manifest.settings)
        manifest.settings.pop("is_default", None)
    except FileNotFoundError:
        raise _fail(folder, "resource.json is missing") from None
    except ValidationError as error:
        raise _fail(folder, f"resource.json is invalid: {error.error_count()} problem(s)") from None
    except ApiError as error:
        raise _fail(folder, f"settings are invalid ({error.code})") from None
    limits = constants.text.max_lengths
    if not manifest.title.strip():
        raise _fail(folder, "title is blank")
    for field in ("title", "subtitle", "description", "author"):
        value = getattr(manifest, field)
        if value is None:
            continue
        limit_key = f"resource_{field}"
        try:
            setattr(manifest, field, pack_localized_text(value, limit_key, limits[limit_key]))
        except ApiError as error:
            raise _fail(folder, f"{limit_key} is invalid ({error.code})") from None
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
    """Read every resource folder, leaving reference checks to engine seeding.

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
    return found


def engine_settings(item: LocalResource, row: resources_db.ResourceRow) -> dict[str, Any]:
    """Read operational engine settings from the manifest and keep dashboard defaults."""
    return {
        **{
            key: value
            for key, value in item.manifest.settings.items()
            if key not in ENGINE_DASHBOARD_SETTINGS
        },
        **{key: value for key, value in row.settings.items() if key in ENGINE_DASHBOARD_SETTINGS},
    }


async def resolve_seed_references(
    connection: Connection,
    settings: dict[str, Any],
    versions: dict[str, int],
    planned: set[tuple[str, str]],
) -> tuple[dict[tuple[ResourceKind, str], str], list[str]]:
    """Resolve current official defaults, accounting for earlier uploads in a dry run."""
    names: dict[tuple[ResourceKind, str], str] = {}
    missing = []
    for kind, name in engine_references(settings):
        target = await resources_db.get_resource(connection, kind, name, aliases=True)
        canonical = target.name if target else name
        if (target and target.official and target.version == versions[kind]) or (
            kind,
            canonical,
        ) in planned:
            names[kind, name] = canonical
        else:
            missing.append(f"{kind} {name}")
    return names, missing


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
    if row.version != version:
        changes.append("version")
    if item.kind == "engine" and row.settings != engine_settings(item, row):
        changes.append("engine settings")
    return changes


async def sync_resource(
    connection: Connection,
    storage: Storage,
    item: LocalResource,
    canonical: str,
    selected_id: UUID | None,
    versions: dict[str, int],
) -> str | None:
    """Stage files under a per-resource lock, then publish under the catalog lock."""
    async with resources_db.holding_files(connection, item.kind, canonical):
        changed = "resource changed while uploading, retry after reviewing"
        staged = await resources_db.get_resource(connection, item.kind, item.name, aliases=True)
        if (staged.id if staged else None) != selected_id or (
            staged and (staged.name != canonical or not staged.official)
        ):
            return changed

        resource_id = staged.id if staged else uuid4()
        storage_name = str(resource_id)
        prefix = (
            resource_files.row_prefix(staged)
            if staged
            else resource_files.resource_prefix(item.kind, storage_name, None, None)
        )
        before = staged.files if staged else {}
        staged_hashes = await resource_files.store(
            storage,
            prefix,
            item.kind,
            {
                name: data
                for name, data in item.files.items()
                if before.get(name) != item.hashes[name]
            },
        )

        async with transaction(connection):
            await resources_db.lock_catalog(connection)
            row = await resources_db.get_resource(connection, item.kind, item.name, aliases=True)
            if (row.id if row else None) != selected_id or (
                row and (not row.official or row.name != canonical)
            ):
                problem = changed
            elif row is None:
                problem = await seed_resource(connection, item, resource_id, storage_name, versions)
            else:
                problem = await update_resource(connection, item, row, versions)
        if problem:
            if staged is None:
                await storage.discard_prefix(prefix)
            else:
                await resource_files.discard_replaced(storage, prefix, staged_hashes, before)
            return problem
        await resource_files.discard_replaced(storage, prefix, before, item.hashes)
    return None


async def update_resource(
    connection: Connection,
    item: LocalResource,
    row: resources_db.ResourceRow,
    versions: dict[str, int],
) -> str | None:
    """Publish updated files and settings against the locked catalog."""
    version = versions[item.kind]
    if item.kind == "engine":
        settings = engine_settings(item, row)
        if row.version != version:
            missing = await resources_db.unavailable_engine_references(
                connection, settings, versions
            )
            if missing:
                return "upgrade these official defaults first: " + ", ".join(
                    f"{kind} {name}" for kind, name in missing
                )
        if settings != row.settings:
            await resources_db.update_metadata(connection, row.id, {"settings": settings})
    if row.files != item.hashes or row.version != version:
        await resources_db.update_files(connection, row.id, item.hashes, version)
    return None


async def seed_resource(
    connection: Connection,
    item: LocalResource,
    resource_id: UUID,
    storage_name: str,
    versions: dict[str, int],
) -> str | None:
    """Publish a new official resource, resolving engine defaults in the locked catalog."""
    manifest = item.manifest
    settings = manifest.settings
    if item.kind == "engine":
        names, missing = await resolve_seed_references(connection, settings, versions, set())
        if missing:
            return f"missing {', '.join(missing)}"
        settings = {
            **settings,
            "skin_locales": {
                locale: names["skin", name] for locale, name in settings["skin_locales"].items()
            },
            **{
                kind: names[kind, settings[kind]]
                for kind in ("skin", "effect", "particle", "background")
                if (kind, settings[kind]) in names
            },
        }
    created = await resources_db.create_resource(
        connection,
        resource_id,
        item.kind,
        item.name,
        None,
        versions[item.kind],
        manifest.title,
        manifest.subtitle,
        manifest.description,
        item.hashes,
        settings,
        author=manifest.author,
        storage_name=storage_name,
    )
    return None if created else "name was taken while uploading, retry"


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
        synced: set[tuple[str, str]] = set()
        for item in found:
            row = await resources_db.get_resource(connection, item.kind, item.name, aliases=True)
            label = f"{item.kind} {item.name}"
            if row is not None and not row.official:
                skipped.add((item.kind, item.name))
                print(f"{label}: an account's resource already has this name, skipped")
                continue
            if not args.apply and item.kind == "engine":
                missing = []
                if row is None:
                    _, missing = await resolve_seed_references(
                        connection, item.manifest.settings, versions, synced
                    )
                elif row.version != versions[item.kind]:
                    unavailable = await resources_db.unavailable_engine_references(
                        connection, engine_settings(item, row), versions
                    )
                    missing = [
                        f"{kind} {name}" for kind, name in unavailable if (kind, name) not in synced
                    ]
                if missing:
                    skipped.add((item.kind, item.name))
                    print(f"{label}: missing {', '.join(missing)}, skipped")
                    continue
            canonical = row.name if row else item.name
            if (item.kind, canonical) in synced:
                skipped.add((item.kind, item.name))
                print(f"{label}: another folder already supplies {canonical!r}, skipped")
                continue
            synced.add((item.kind, canonical))
            if canonical != item.name:
                label += f" (now {canonical})"
            changes = describe(item, row, versions[item.kind])
            print(f"{label}: {', '.join(changes) if changes else 'up to date'}")
            if not args.apply or not changes:
                continue
            problem = await sync_resource(
                connection, storage, item, canonical, row.id if row else None, versions
            )
            if problem:
                skipped.add((item.kind, item.name))
                print(f"{label}: {problem}, skipped")
        records = await connection.fetch(
            "SELECT kind, name FROM resources WHERE official ORDER BY kind, name"
        )
        for record in records:
            if (record["kind"], record["name"]) not in synced:
                print(
                    f"{record['kind']} {record['name']}: official but not in resources/, left alone"
                )
        if not args.apply:
            print("Dry run: nothing uploaded. Run again with --apply.")
        if skipped:
            raise SystemExit(f"{len(skipped)} resource(s) skipped, see the reasons above")
    finally:
        await connection.close()
        if args.apply:
            await storage.close()


def main() -> None:
    """Parse the command line and upload the official resources."""
    parser = argparse.ArgumentParser(
        description=(
            "Upload resources/<kind>/<name>/ as official resources. "
            "Update their files and operational engine settings. Dry run by default."
        )
    )
    add_config_argument(parser)
    add_constants_argument(parser)
    parser.add_argument("--apply", action="store_true", help="upload and write the database")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
