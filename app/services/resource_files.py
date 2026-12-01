import hashlib
from collections.abc import Mapping
from uuid import UUID

from app.database.resources import ResourceRow
from app.resource_kinds import CONTENT_TYPES, SLOTS, FileFormat, ResourceKind
from app.services.storage import Storage

# official resources have one shared folder, everyone else's live under their account like chart files
OFFICIAL_PREFIX = "resources/official/"


def owner_prefix(owner_id: str) -> str:
    """Name the storage folder holding every resource an account uploaded.

    Args:
        owner_id: Sonolus account id.

    Returns:
        str: The prefix.
    """
    return f"resources/{owner_id}/"


def resource_prefix(
    kind: ResourceKind, name: str, owner_id: str | None, resource_id: UUID | None
) -> str:
    """Name a resource's storage folder.

    Args:
        kind: Resource kind.
        name: Resource name.
        owner_id: Uploading account, None for an official resource.
        resource_id: Resource id, only needed for an account's resource.

    Returns:
        str: The prefix.
    """
    if owner_id is None:
        return f"{OFFICIAL_PREFIX}{kind}/{name}/"
    return f"{owner_prefix(owner_id)}{kind}/{resource_id}/"


def row_prefix(row: ResourceRow) -> str:
    """Name a stored resource's storage folder.

    Args:
        row: The resource.

    Returns:
        str: The prefix.
    """
    return resource_prefix(row.kind, row.storage_name or row.name, row.owner_id, row.id)


def sha1_hex(data: bytes) -> str:
    """Hash file contents the way Sonolus locates them.

    Args:
        data: File contents.

    Returns:
        str: Hex SHA-1.
    """
    return hashlib.sha1(data).hexdigest()


async def store(
    storage: Storage, prefix: str, kind: ResourceKind, files: Mapping[str, bytes]
) -> dict[str, str]:
    """Upload a resource's files under their hashes.

    Args:
        storage: Object storage.
        prefix: The resource's storage folder.
        kind: Resource kind.
        files: Contents keyed by item field.

    Returns:
        dict[str, str]: SHA-1 keyed by item field.
    """
    formats: dict[str, FileFormat] = {slot.name: slot.format for slot in SLOTS[kind]}
    hashes = {name: sha1_hex(data) for name, data in files.items()}
    await storage.put_many(
        (prefix + hashes[name], data, CONTENT_TYPES[formats[name]]) for name, data in files.items()
    )
    return hashes


async def discard_replaced(
    storage: Storage, prefix: str, before: Mapping[str, str], after: Mapping[str, str]
) -> None:
    """Delete the files a change stopped using.

    Args:
        storage: Object storage.
        prefix: The resource's storage folder.
        before: SHA-1 per item field before the change.
        after: SHA-1 per item field after it.
    """
    unused = set(before.values()) - set(after.values())
    if unused:
        await storage.discard_keys(prefix + digest for digest in sorted(unused))
