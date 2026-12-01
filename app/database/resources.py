import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, field_validator

from app.database.charts import like_pattern
from app.database.core import Connection, fetch_all, fetch_one, fetch_value
from app.resource_kinds import ResourceKind

COLUMNS = """
    r.id, r.kind, r.name, r.official, r.owner_id, a.sonolus_username AS owner_username,
    a.sonolus_handle AS owner_handle, r.author, r.version, r.title, r.subtitle, r.description,
    r.files, r.settings, r.tags, r.aliases, r.storage_name, r.created_at, r.updated_at
"""
FROM = "FROM resources r LEFT JOIN accounts a ON a.sonolus_id = r.owner_id"


class ResourceRow(BaseModel):
    """An engine, skin, particle or effect.

    Attributes:
        id: Resource id.
        kind: Resource kind.
        name: Sonolus item name, unique within the kind.
        official: Whether it comes from the repo, with no owner.
        owner_id: Uploading account, None for official ones.
        owner_username: Owner's Sonolus username.
        owner_handle: Owner's Sonolus handle.
        author: Free-text credit of an official resource.
        version: Sonolus item version its files were uploaded under.
        title: Title.
        subtitle: Subtitle.
        description: Description.
        files: SHA-1 of each file, keyed by item field.
        settings: Kind-specific settings.
        created_at: When it was created.
        updated_at: When it last changed.
    """

    id: UUID
    kind: ResourceKind
    name: str
    official: bool
    owner_id: str | None
    owner_username: str | None
    owner_handle: int | None
    author: str | None
    version: int
    title: str
    subtitle: str
    description: str
    files: dict[str, str]
    settings: dict[str, Any]
    tags: list[dict[str, str]]
    aliases: list[str]
    storage_name: str | None
    created_at: datetime
    updated_at: datetime

    @field_validator("files", "settings", "tags", mode="before")
    @classmethod
    def _decode(cls, value: Any) -> Any:
        """Decode the jsonb columns, which arrive as text.

        Args:
            value: Raw column value.

        Returns:
            Any: The decoded value.
        """
        return json.loads(value) if isinstance(value, str) else value


# keeps resources uploaded under the current Sonolus version of their kind, $1 holds the versions as jsonb
CURRENT = "r.version = ($1::jsonb ->> r.kind)::integer"


async def get_resource(
    connection: Connection,
    kind: ResourceKind,
    name: str,
    lock: bool = False,
    *,
    aliases: bool = False,
) -> ResourceRow | None:
    """Fetch a resource by kind and name, outdated ones included.

    Args:
        connection: Database connection, inside a transaction when locking.
        kind: Resource kind.
        name: Resource name.
        lock: Lock the row until the transaction ends.
        aliases: Also look up previous item names.

    Returns:
        ResourceRow | None: The resource, or None.
    """
    return await fetch_one(
        connection,
        ResourceRow,
        f"SELECT {COLUMNS} {FROM} WHERE r.kind = $1 AND "
        + ("(r.name = $2 OR $2 = ANY(r.aliases))" if aliases else "r.name = $2")
        + (" FOR UPDATE OF r" if lock else ""),
        kind,
        name,
    )


async def get_resource_by_id(connection: Connection, resource_id: UUID) -> ResourceRow | None:
    """Fetch a resource by id.

    Args:
        connection: Database connection.
        resource_id: Resource id.

    Returns:
        ResourceRow | None: The resource, or None.
    """
    return await fetch_one(
        connection, ResourceRow, f"SELECT {COLUMNS} {FROM} WHERE r.id = $1", resource_id
    )


async def list_resources(
    connection: Connection,
    versions: dict[str, int],
    kind: ResourceKind | None,
    official: bool | None,
    query: str | None,
    page: int,
    page_size: int,
) -> tuple[list[ResourceRow], int]:
    """List current resources, official ones first by title, the rest newest first.

    Args:
        connection: Database connection.
        versions: Current Sonolus version per kind.
        kind: Only this kind.
        official: Only official or only unofficial ones.
        query: Substring of the title, description or author.
        page: Zero-based page.
        page_size: Resources per page.

    Returns:
        tuple[list[ResourceRow], int]: The page and the total count.
    """
    args: list[object] = [json.dumps(versions)]
    where = [CURRENT]
    if kind is not None:
        args.append(kind)
        where.append(f"r.kind = ${len(args)}")
    if official is not None:
        args.append(official)
        where.append(f"r.official = ${len(args)}")
    if query:
        args.append(like_pattern(query))
        placeholder = f"${len(args)}"
        columns = (
            "lower(r.name)",
            "lower(r.title)",
            "lower(r.description)",
            "lower(COALESCE(r.author, ''))",
            "lower(COALESCE(a.sonolus_username || '#' || a.sonolus_handle, ''))",
        )
        where.append(
            "(" + " OR ".join(f"{c} LIKE {placeholder} ESCAPE '\\'" for c in columns) + ")"
        )
    condition = " AND ".join(where)
    total = await fetch_value(connection, f"SELECT count(*) {FROM} WHERE {condition}", *args)
    rows = await fetch_all(
        connection,
        ResourceRow,
        f"""
        SELECT {COLUMNS} {FROM} WHERE {condition}
        ORDER BY r.official DESC, CASE WHEN r.official THEN lower(r.title) END, r.created_at DESC, r.id
        LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
        """,
        *args,
        page_size,
        page * page_size,
    )
    return rows, int(total)


async def list_official(connection: Connection, versions: dict[str, int]) -> list[ResourceRow]:
    """List every current official resource, for the Sonolus server.

    Args:
        connection: Database connection.
        versions: Current Sonolus version per kind.

    Returns:
        list[ResourceRow]: The resources by kind and title.
    """
    return await fetch_all(
        connection,
        ResourceRow,
        f"""
        SELECT {COLUMNS} {FROM} WHERE r.official AND {CURRENT}
        ORDER BY r.kind, lower(r.title), r.name
        """,
        json.dumps(versions),
    )


async def create_resource(
    connection: Connection,
    resource_id: UUID,
    kind: ResourceKind,
    name: str,
    owner_id: str | None,
    version: int,
    title: str,
    subtitle: str,
    description: str,
    files: dict[str, str],
    settings: dict[str, Any],
    *,
    author: str | None = None,
    tags: list[dict[str, str]] | None = None,
    storage_name: str | None = None,
) -> bool:
    """Add an official or community resource.

    Args:
        connection: Database connection.
        resource_id: New resource id, its storage folder is named after it.
        kind: Resource kind.
        name: Resource name.
        owner_id: Uploading account, None for an official resource.
        version: Current Sonolus version of the kind.
        title: Title.
        subtitle: Subtitle.
        description: Description.
        files: SHA-1 of each file, keyed by item field.
        settings: Default settings of the kind.
        author: Credit for an official resource.
        tags: Sonolus resource tags.
        storage_name: Stable directory for a new official resource.

    Returns:
        bool: False when the kind already has a resource with that name.
    """
    value = await fetch_value(
        connection,
        """
        INSERT INTO resources (
            id, kind, name, owner_id, official, version, title, subtitle, description,
            files, settings, author, tags, storage_name
        )
        VALUES (
            $1, $2, $3, $4, $4::text IS NULL, $5, $6, $7, $8,
            $9::jsonb, $10::jsonb, $11, $12::jsonb, $13
        )
        ON CONFLICT (kind, name) DO NOTHING RETURNING id
        """,
        resource_id,
        kind,
        name,
        owner_id,
        version,
        title,
        subtitle,
        description,
        json.dumps(files),
        json.dumps(settings),
        author,
        json.dumps(tags or []),
        storage_name,
    )
    return value is not None


async def update_metadata(
    connection: Connection, resource_id: UUID, changes: dict[str, Any]
) -> None:
    """Change a resource's text, author credit or settings.

    Args:
        connection: Database connection.
        resource_id: Resource id.
        changes: Column to new value, among title, subtitle, description, author and settings.
    """
    allowed = (
        "name",
        "aliases",
        "storage_name",
        "title",
        "subtitle",
        "description",
        "author",
        "settings",
        "tags",
    )
    json_columns = {"settings", "tags"}
    sets: list[str] = []
    args: list[object] = [resource_id]
    for column in allowed:
        if column in changes:
            value = changes[column]
            args.append(json.dumps(value) if column in json_columns else value)
            sets.append(f"{column} = ${len(args)}" + ("::jsonb" if column in json_columns else ""))
    if not sets:
        return
    await connection.execute(
        f"UPDATE resources SET {', '.join(sets)}, updated_at = CURRENT_TIMESTAMP WHERE id = $1",
        *args,
    )


async def lock_catalog(connection: Connection) -> None:
    """Serialize writes to names, engine references, and the server default."""
    await connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('resource-catalog', 0))"
    )


async def clear_other_defaults(connection: Connection, resource_id: UUID) -> None:
    """Keep only one server default engine."""
    await connection.execute(
        """
        UPDATE resources SET settings = settings - 'is_default', updated_at = CURRENT_TIMESTAMP
        WHERE kind = 'engine' AND id <> $1 AND settings -> 'is_default' = 'true'::jsonb
        """,
        resource_id,
    )


async def rename_references(connection: Connection, kind: ResourceKind, old: str, new: str) -> None:
    """Update engine and skin settings that refer to a renamed item."""
    if kind == "engine":
        await connection.execute(
            """
            UPDATE resources SET
                settings = jsonb_set(
                    settings, '{engines}',
                    to_jsonb(array_replace(ARRAY(
                        SELECT jsonb_array_elements_text(settings -> 'engines')
                    ), $1, $2))
                ),
                updated_at = CURRENT_TIMESTAMP
            WHERE kind = 'skin' AND (settings -> 'engines') ? $1
            """,
            old,
            new,
        )
        return
    await connection.execute(
        """
        UPDATE resources SET
            settings = jsonb_set(settings, ARRAY[$1::text], to_jsonb($3::text)),
            updated_at = CURRENT_TIMESTAMP
        WHERE kind = 'engine' AND settings ->> $1 = $2
        """,
        kind,
        old,
        new,
    )
    if kind == "skin":
        await connection.execute(
            """
            UPDATE resources SET
                settings = jsonb_set(settings, '{skin_locales}', (
                    SELECT jsonb_object_agg(locale.key, CASE WHEN locale.value = $1
                        THEN $2 ELSE locale.value END)
                    FROM jsonb_each_text(settings -> 'skin_locales') locale
                )),
                updated_at = CURRENT_TIMESTAMP
            WHERE kind = 'engine' AND EXISTS (
                SELECT 1 FROM jsonb_each_text(settings -> 'skin_locales') locale
                WHERE locale.value = $1
            )
            """,
            old,
            new,
        )


async def update_files(
    connection: Connection, resource_id: UUID, files: dict[str, str], version: int
) -> None:
    """Replace a resource's files, which also gives it the current Sonolus version.

    Args:
        connection: Database connection.
        resource_id: Resource id.
        files: SHA-1 of every file, keyed by item field.
        version: Current Sonolus version of the kind.
    """
    await connection.execute(
        """
        UPDATE resources SET files = $2::jsonb, version = $3, updated_at = CURRENT_TIMESTAMP
        WHERE id = $1
        """,
        resource_id,
        json.dumps(files),
        version,
    )


async def delete_resource(connection: Connection, resource_id: UUID) -> None:
    """Delete a resource.

    Args:
        connection: Database connection.
        resource_id: Resource id.
    """
    await connection.execute("DELETE FROM resources WHERE id = $1", resource_id)


async def engines_using(connection: Connection, kind: ResourceKind, name: str) -> list[str]:
    """List the official engines whose settings point at a resource.

    Args:
        connection: Database connection.
        kind: Resource kind.
        name: Resource name.

    Returns:
        list[str]: Engine names.
    """
    if kind == "engine":
        return []
    condition = (
        "(settings ->> 'skin' = $1 OR EXISTS ("
        "SELECT 1 FROM jsonb_each_text(settings -> 'skin_locales') locale WHERE locale.value = $1))"
        if kind == "skin"
        else f"settings ->> '{kind}' = $1"
    )
    records = await connection.fetch(
        f"SELECT name FROM resources WHERE kind = 'engine' AND {condition} ORDER BY name", name
    )
    return [record["name"] for record in records]


FILES_LOCK = "hashtextextended('resource:' || $1::text || ':' || $2::text, 0)"


@asynccontextmanager
async def holding_files(
    connection: Connection, kind: ResourceKind, name: str
) -> AsyncGenerator[None, None]:
    """Keep everyone else from changing a resource's files until the block ends.

    Storing, recording and cleaning up files happen one resource change at a time, so a cleanup
    never deletes a file another change has just started using again.

    Args:
        connection: Database connection, held for the whole block.
        kind: Resource kind.
        name: Resource name.

    Returns:
        AsyncGenerator[None, None]: Context holding the lock.
    """
    await connection.execute(f"SELECT pg_advisory_lock({FILES_LOCK})", kind, name)
    try:
        yield
    finally:
        await connection.execute(f"SELECT pg_advisory_unlock({FILES_LOCK})", kind, name)


async def official_names(
    connection: Connection, kind: ResourceKind, names: list[str], version: int
) -> set[str]:
    """Find which of these names are official resources of a kind.

    Args:
        connection: Database connection, inside a transaction when locking.
        kind: Resource kind.
        names: Names to look up.
        version: Required Sonolus item version.

    Returns:
        set[str]: The ones that exist and are official.
    """
    records = await connection.fetch(
        "SELECT name FROM resources WHERE kind = $1 AND official"
        " AND name = ANY($2::text[]) AND version = $3",
        kind,
        names,
        version,
    )
    return {record["name"] for record in records}


async def put_official(
    connection: Connection,
    kind: ResourceKind,
    name: str,
    author: str | None,
    version: int,
    title: str,
    subtitle: str,
    description: str,
    files: dict[str, str],
    settings: dict[str, Any],
) -> bool:
    """Add or fully replace an official resource from the repo.

    Args:
        connection: Database connection.
        kind: Resource kind.
        name: Resource name.
        author: Free-text credit.
        version: Current Sonolus version of the kind.
        title: Title.
        subtitle: Subtitle.
        description: Description.
        files: SHA-1 of every file, keyed by item field.
        settings: Kind-specific settings.

    Returns:
        bool: False when an account's resource already has the name.
    """
    value = await fetch_value(
        connection,
        """
        INSERT INTO resources (
            kind, name, official, owner_id, author, version, title, subtitle, description, files,
            settings
        )
        VALUES ($1, $2, true, NULL, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb)
        ON CONFLICT (kind, name) DO UPDATE SET
            author = EXCLUDED.author, version = EXCLUDED.version, title = EXCLUDED.title,
            subtitle = EXCLUDED.subtitle, description = EXCLUDED.description,
            files = EXCLUDED.files, settings = EXCLUDED.settings, updated_at = CURRENT_TIMESTAMP
        WHERE resources.official
        RETURNING id
        """,
        kind,
        name,
        author,
        version,
        title,
        subtitle,
        description,
        json.dumps(files),
        json.dumps(settings),
    )
    return value is not None


async def make_official(
    connection: Connection, resource_id: UUID, author: str | None, settings: dict[str, Any]
) -> None:
    """Turn an account's resource into an official one with no owner.

    Args:
        connection: Database connection.
        resource_id: Resource id.
        author: Free-text credit, usually the former owner.
        settings: Kind-specific settings it now uses.
    """
    await connection.execute(
        """
        UPDATE resources
        SET official = true, owner_id = NULL, author = $2, settings = $3::jsonb,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = $1
        """,
        resource_id,
        author,
        json.dumps(settings),
    )
