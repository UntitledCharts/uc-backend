import json
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from pydantic import Field

from app.auth.principal import Principal, auth
from app.context import AppContext, get_context
from app.database import resources as resources_db
from app.database.core import Connection, transaction
from app.database.resources import ResourceRow
from app.errors import bad_request, conflict, not_found
from app.models import present, schemas
from app.resource_kinds import (
    BUILTIN_BACKGROUND,
    SLOTS,
    THUMBNAIL,
    USER_KINDS,
    ResourceKind,
    check_file,
    default_settings,
    parse_settings,
)
from app.resource_text import pack_localized_text
from app.routers.charts import parse_json_form
from app.services import resource_files, staff_log
from app.services.uploads import read_limited

router = APIRouter(prefix="/v1/resources", tags=["resources"])

NAME_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
Files = Annotated[UploadFile | None, File()]


class NewResource(schemas.Schema):
    """An account's new skin, particle or effect.

    Attributes:
        name: Initial Sonolus item name, unique within the kind.
        title: Title.
        subtitle: Subtitle.
        description: Description.
    """

    name: str = Field(pattern=NAME_PATTERN)
    title: str
    subtitle: str = ""
    description: str = ""
    tags: list[schemas.ResourceTag] = Field(default_factory=list, max_length=20)


class NewOfficialResource(NewResource):
    """An official resource uploaded from the staff dashboard."""

    author: str = ""


class ResourceEdit(schemas.Schema):
    """Changes to a resource; author and settings are only for official ones.

    Attributes:
        name: New Sonolus item name, for official resources.
        title: New title.
        subtitle: New subtitle.
        description: New description.
        author: New free-text credit, blank clears it.
        settings: Setting keys to update. Omit is_default to keep an engine’s default status.
        skin_locale_changes: Individual engine locale overrides to set or remove (null).
        tags: New Sonolus tags, replacing the existing list.
    """

    name: str | None = Field(default=None, pattern=NAME_PATTERN)
    title: str | None = None
    subtitle: str | None = None
    description: str | None = None
    author: str | None = None
    settings: dict[str, Any] | None = None
    skin_locale_changes: dict[str, str | None] | None = None
    tags: list[schemas.ResourceTag] | None = Field(default=None, max_length=20)


def _versions(context: AppContext) -> dict[str, int]:
    """Read the Sonolus version of every kind.

    Args:
        context: App context.

    Returns:
        dict[str, int]: Version per kind.
    """
    return context.constants.resources.versions.model_dump()


def _present(context: AppContext, row: ResourceRow) -> schemas.Resource:
    """Present a resource.

    Args:
        context: App context.
        row: The resource.

    Returns:
        schemas.Resource: The resource.
    """
    return present.resource(row, context.storage, _versions(context)[row.kind])


def _text(context: AppContext, value: str, field: str, required: bool = False) -> str:
    """Trim a text field and enforce its length limit.

    Args:
        context: App context.
        value: Submitted text.
        field: Limit name.
        required: Refuse it blank.

    Returns:
        str: The trimmed text.
    """
    text = value.strip()
    if required and not text:
        raise bad_request("error.resource.title_required")
    return pack_localized_text(text, field, context.constants.text.max_lengths[field])


def _tags(context: AppContext, tags: list[schemas.ResourceTag]) -> list[dict[str, str]]:
    result = []
    for tag in tags:
        title = _text(context, tag.title or "", "resource_title")
        icon = (tag.icon or "").strip()
        if len(icon) > 100 or not (title or icon):
            raise bad_request("error.resource.invalid_tag")
        result.append({key: value for key, value in (("title", title), ("icon", icon)) if value})
    return result


async def _read_files(
    context: AppContext,
    kind: ResourceKind,
    uploads: dict[str, UploadFile | None],
    whole: bool,
    *,
    allow_empty: bool = False,
) -> dict[str, bytes]:
    """Read and check uploaded resource files.

    Args:
        context: App context.
        kind: Resource kind.
        uploads: Uploaded file per form field.
        whole: Require every file the kind needs, as for a new resource.
        allow_empty: Accept a multipart save that only changes metadata.

    Returns:
        dict[str, bytes]: Contents keyed by item field.
    """
    limits = context.constants.resources
    slots = {slot.field: slot for slot in SLOTS[kind]}
    foreign = sorted(field for field, upload in uploads.items() if upload and field not in slots)
    if foreign:
        raise bad_request("error.resource.unexpected_file", field=foreign[0], kind=kind)
    files: dict[str, bytes] = {}
    for field, slot in slots.items():
        upload = uploads.get(field)
        if upload is None:
            if whole and slot.required:
                raise bad_request("error.resource.file_required", field=field)
            continue
        data = await read_limited(upload, limits.max_file_size, field)
        check_file(slot, data, limits.max_decompressed_size)
        files[slot.name] = data
    if not files and not allow_empty:
        raise bad_request("error.resource.no_files")
    return files


async def _load(
    connection: Connection,
    kind: ResourceKind,
    name: str,
    lock: bool = False,
    *,
    aliases: bool = False,
) -> ResourceRow:
    """Fetch a resource or answer 404.

    Args:
        connection: Database connection.
        kind: Resource kind.
        name: Resource name.
        lock: Lock its row until the transaction ends.
        aliases: Also look up previous item names.

    Returns:
        ResourceRow: The resource.
    """
    row = await resources_db.get_resource(connection, kind, name, lock, aliases=aliases)
    if row is None:
        raise not_found("error.resource.not_found", kind=kind, name=name)
    return row


def _require_open(context: AppContext) -> None:
    """Refuse every change to community resources while they're closed.

    Args:
        context: App context.
    """
    if not context.constants.resources.uploads_open:
        raise bad_request("error.resource.uploads_closed")


def _require_manage(context: AppContext, principal: Principal, row: ResourceRow) -> bool:
    """Check the caller may change a resource.

    Official resources need resources.official; an account's resource needs its owner or
    resources.moderate, and community resources must be open.

    Args:
        context: App context.
        principal: The caller.
        row: The resource.

    Returns:
        bool: Whether it's a staff action worth logging, as opposed to an owner changing their own.
    """
    if not row.official:
        _require_open(context)
    if row.official:
        principal.require_permission("resources.official")
        return True
    if principal.sonolus_id is not None and principal.sonolus_id == row.owner_id:
        return False
    principal.require_permission("resources.moderate")
    return True


def _check_identity(row: ResourceRow, expected_id: UUID | None) -> None:
    if expected_id is not None and row.id != expected_id:
        raise conflict("error.resource.changed")


async def _check_references(
    connection: Connection, settings: dict[str, Any], versions: dict[str, int]
) -> None:
    """Keep engine defaults on current official resources."""
    missing = await resources_db.unavailable_engine_references(connection, settings, versions)
    if missing:
        kind, name = missing[0]
        raise bad_request("error.resource.unknown_reference", kind=kind, name=name)


async def _check_name(
    connection: Connection, kind: ResourceKind, name: str, current: ResourceRow | None = None
) -> None:
    named = await resources_db.get_resource(connection, kind, name, aliases=True)
    if (kind == "background" and name in {BUILTIN_BACKGROUND, "configured"}) or (
        named is not None and (current is None or named.id != current.id)
    ):
        raise conflict("error.resource.name_taken", kind=kind, name=name)


def _target(row: ResourceRow) -> str:
    """Name a resource in the staff log.

    Args:
        row: The resource.

    Returns:
        str: ``kind:name``.
    """
    return f"{row.kind}:{row.name}"


@router.get("", response_model=schemas.Page[schemas.Resource])
async def list_resources(
    context: Annotated[AppContext, Depends(get_context)],
    kind: ResourceKind | None = None,
    official: bool | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
) -> schemas.Page[schemas.Resource]:
    """List resources on the current Sonolus versions, official ones first.

    Args:
        context: App context.
        kind: Only this kind.
        official: Only official or only unofficial ones.
        q: Substring of the title, description or author.
        page: Zero-based page.

    Returns:
        schemas.Page[schemas.Resource]: The page.
    """
    page_size = context.constants.resources.page_size
    async with context.database.connection() as connection:
        rows, total = await resources_db.list_resources(
            connection,
            _versions(context),
            kind,
            official,
            q.strip() if q else None,
            page,
            page_size,
        )
    return schemas.Page[schemas.Resource](
        items=[_present(context, row) for row in rows],
        page=page,
        page_count=present.page_count(total, page_size),
    )


@router.get("/official", response_model=list[schemas.Resource])
async def list_official(
    context: Annotated[AppContext, Depends(get_context)],
) -> list[schemas.Resource]:
    """List every official resource on the current Sonolus versions, for the Sonolus server.

    Args:
        context: App context.

    Returns:
        list[schemas.Resource]: The resources by kind and title.
    """
    async with context.database.connection() as connection:
        rows = await resources_db.list_official(connection, _versions(context))
    return [_present(context, row) for row in rows]


@router.get("/official/manage", response_model=list[schemas.Resource])
async def list_managed_official(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> list[schemas.Resource]:
    """List all official resources for staff, including files due for a version upgrade."""
    principal.require_permission("resources.official")
    async with context.database.connection() as connection:
        rows = await resources_db.list_official(connection)
    return [_present(context, row) for row in rows]


@router.post("/official/{kind}", response_model=schemas.Resource, status_code=201)
async def create_official_resource(
    kind: ResourceKind,
    data: Annotated[str, Form()],
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
    thumbnail: Files = None,
    data_file: Files = None,
    texture: Files = None,
    audio: Files = None,
    image: Files = None,
    configuration: Files = None,
) -> schemas.Resource:
    """Add an official resource with the metadata and files supplied by staff."""
    principal.require_permission("resources.official")
    if kind == "engine":
        raise bad_request("error.resource.engine_managed_in_repo")
    body = parse_json_form(NewOfficialResource, data)
    assert isinstance(body, NewOfficialResource)
    title = _text(context, body.title, "resource_title", required=True)
    subtitle = _text(context, body.subtitle, "resource_subtitle")
    description = _text(context, body.description, "resource_description")
    author = _text(context, body.author, "resource_author") or None
    tags = _tags(context, body.tags)
    files = await _read_files(
        context,
        kind,
        {
            "thumbnail": thumbnail,
            "data": data_file,
            "texture": texture,
            "audio": audio,
            "image": image,
            "configuration": configuration,
        },
        whole=True,
    )
    resource_id = uuid4()
    storage_name = str(resource_id)
    prefix = resource_files.resource_prefix(kind, storage_name, None, None)
    commit_started = False
    try:
        hashes = await resource_files.store(context.storage, prefix, kind, files)
        async with context.database.transaction() as connection:
            await resources_db.lock_catalog(connection)
            await _check_name(connection, kind, body.name)
            if not await resources_db.create_resource(
                connection,
                resource_id,
                kind,
                body.name,
                None,
                _versions(context)[kind],
                title,
                subtitle,
                description,
                hashes,
                default_settings(kind),
                author=author,
                tags=tags,
                storage_name=storage_name,
            ):
                raise conflict("error.resource.name_taken", kind=kind, name=body.name)
            row = await _load(connection, kind, body.name)
            await staff_log.record(
                context,
                connection,
                principal,
                "resource_create",
                "resource",
                _target(row),
                None,
                title,
            )
            commit_started = True
    except Exception:
        # A commit or post-commit callback can fail after PostgreSQL has saved the row.
        if not commit_started:
            await context.storage.discard_prefix(prefix)
        raise
    return _present(context, row)


@router.get("/{kind}/{name}", response_model=schemas.Resource)
async def get_resource(
    kind: ResourceKind,
    name: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> schemas.Resource:
    """Return one resource, outdated ones included, saying whether the caller owns it.

    Args:
        kind: Resource kind.
        name: Resource name.
        context: App context.
        principal: The caller, anyone.

    Returns:
        schemas.Resource: The resource.
    """
    async with context.database.connection() as connection:
        row = await _load(connection, kind, name, aliases=True)
    resource = _present(context, row)
    resource.is_own = principal.sonolus_id is not None and principal.sonolus_id == row.owner_id
    return resource


@router.post("/{kind}", response_model=schemas.Resource, status_code=201)
async def create_resource(
    kind: ResourceKind,
    data: Annotated[str, Form()],
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
    thumbnail: Files = None,
    data_file: Files = None,
    texture: Files = None,
    audio: Files = None,
) -> schemas.Resource:
    """Upload an account's own skin, particle or effect.

    Engines only come from the repo. The JSON ``data`` field holds the name and texts; the files
    are ``thumbnail``, ``data_file`` (the gzip JSON data) and ``texture`` or ``audio``.

    Args:
        kind: skin, particle or effect.
        data: JSON with name, title, subtitle and description.
        context: App context.
        principal: The uploader.
        thumbnail: Thumbnail PNG.
        data_file: Gzip JSON data.
        texture: Texture PNG, skins and particles.
        audio: Audio zip, effects.

    Returns:
        schemas.Resource: The new resource.
    """
    _require_open(context)
    if kind not in USER_KINDS:
        raise bad_request("error.resource.official_only", kind=kind)
    owner = principal.require_account()
    body = parse_json_form(NewResource, data)
    assert isinstance(body, NewResource)
    title = _text(context, body.title, "resource_title", required=True)
    subtitle = _text(context, body.subtitle, "resource_subtitle")
    description = _text(context, body.description, "resource_description")
    tags = _tags(context, body.tags)
    files = await _read_files(
        context,
        kind,
        {"thumbnail": thumbnail, "data": data_file, "texture": texture, "audio": audio},
        whole=True,
    )
    resource_id = uuid4()
    prefix = resource_files.resource_prefix(kind, body.name, owner.sonolus_id, resource_id)
    commit_started = False
    try:
        hashes = await resource_files.store(context.storage, prefix, kind, files)
        async with context.database.transaction() as connection:
            await resources_db.lock_catalog(connection)
            await _check_name(connection, kind, body.name)
            if not await resources_db.create_resource(
                connection,
                resource_id,
                kind,
                body.name,
                owner.sonolus_id,
                _versions(context)[kind],
                title,
                subtitle,
                description,
                hashes,
                default_settings(kind),
                tags=tags,
            ):
                raise conflict("error.resource.name_taken", kind=kind, name=body.name)
            row = await _load(connection, kind, body.name)
            commit_started = True
    except Exception:
        if not commit_started:
            await context.storage.discard_prefix(prefix)
        raise
    return _present(context, row)


async def _apply_metadata(
    context: AppContext,
    connection: Connection,
    principal: Principal,
    row: ResourceRow,
    body: ResourceEdit,
    saved_version: int,
    staff: bool,
) -> None:
    """Apply metadata with the resource row and catalog locked in the same transaction."""
    kind = row.kind
    if not row.official and (
        body.name is not None
        or body.author is not None
        or body.settings is not None
        or body.skin_locale_changes is not None
    ):
        raise bad_request("error.resource.official_only", kind=kind)
    changes: dict[str, Any] = {}
    if body.title is not None:
        changes["title"] = _text(context, body.title, "resource_title", required=True)
    if body.subtitle is not None:
        changes["subtitle"] = _text(context, body.subtitle, "resource_subtitle")
    if body.description is not None:
        changes["description"] = _text(context, body.description, "resource_description")
    if body.author is not None:
        changes["author"] = _text(context, body.author, "resource_author") or None
    if body.tags is not None:
        changes["tags"] = _tags(context, body.tags)
    if body.settings is not None or body.skin_locale_changes is not None:
        settings = {**row.settings, **(body.settings or {})}
        if body.skin_locale_changes is not None:
            if kind != "engine" or "skin_locales" in (body.settings or {}):
                raise bad_request("error.resource.invalid_settings", kind=kind)
            locales = dict(settings.get("skin_locales", {}))
            for locale, skin in body.skin_locale_changes.items():
                if skin is None:
                    locales.pop(locale, None)
                else:
                    locales[locale] = skin
            settings["skin_locales"] = locales
        settings = parse_settings(kind, settings)
        if kind == "engine":
            versions = _versions(context)
            await _check_references(connection, settings, versions)
            if settings["is_default"] and not row.settings.get("is_default"):
                if saved_version != versions[kind]:
                    raise bad_request("error.resource.outdated_engine")
                await resources_db.clear_other_defaults(connection, row.id)
        changes["settings"] = settings
    if body.name is not None and body.name != row.name:
        await _check_name(connection, kind, body.name, row)
        changes.update(
            name=body.name,
            aliases=[alias for alias in [*row.aliases, row.name] if alias != body.name],
            storage_name=row.storage_name or row.name,
        )
        await resources_db.rename_references(connection, kind, row.name, body.name)
    changed = {column: value for column, value in changes.items() if getattr(row, column) != value}
    if changed:
        await resources_db.update_metadata(connection, row.id, changed)
        if staff:
            await staff_log.record(
                context,
                connection,
                principal,
                "resource_edit",
                "resource",
                _target(row),
                json.dumps({column: getattr(row, column) for column in changed}),
                json.dumps(changed),
            )


def _resource_uploads(
    thumbnail: Files = None,
    data_file: Files = None,
    texture: Files = None,
    audio: Files = None,
    play_data: Files = None,
    watch_data: Files = None,
    preview_data: Files = None,
    tutorial_data: Files = None,
    configuration: Files = None,
    rom: Files = None,
    image: Files = None,
) -> dict[str, UploadFile | None]:
    return {
        "thumbnail": thumbnail,
        "data": data_file,
        "texture": texture,
        "audio": audio,
        "play_data": play_data,
        "watch_data": watch_data,
        "preview_data": preview_data,
        "tutorial_data": tutorial_data,
        "configuration": configuration,
        "rom": rom,
        "image": image,
    }


async def _save_resource(
    context: AppContext,
    principal: Principal,
    kind: ResourceKind,
    name: str,
    expected_id: UUID | None,
    *,
    body: ResourceEdit | None = None,
    uploads: dict[str, UploadFile | None] | None = None,
) -> schemas.Resource:
    """Stage any files, then publish file references and metadata in one commit."""
    files = {}
    if uploads is not None:
        async with context.database.connection() as connection:
            original = await _load(connection, kind, name)
        _require_manage(context, principal, original)
        _check_identity(original, expected_id)
        expected_id = original.id
        files = await _read_files(context, kind, uploads, whole=False, allow_empty=body is not None)

    async with (
        context.database.connection() as connection,
        resources_db.holding_files(connection, kind, name),
    ):
        hashes: dict[str, str] = {}
        if files:
            current = await _load(connection, kind, name)
            _require_manage(context, principal, current)
            _check_identity(current, expected_id)
            prefix = resource_files.row_prefix(current)
            hashes = await resource_files.store(context.storage, prefix, kind, files)

        commit_started = False
        try:
            async with transaction(connection):
                if body is not None or hashes:
                    await resources_db.lock_catalog(connection)
                row = await _load(connection, kind, name, lock=True)
                staff = _require_manage(context, principal, row)
                _check_identity(row, expected_id)
                versions = _versions(context)
                # Thumbnails do not establish compatibility with a new Sonolus version.
                runtime_files = {
                    slot.name for slot in SLOTS[kind] if slot.required and slot != THUMBNAIL
                }
                version = versions[kind] if runtime_files <= hashes.keys() else row.version
                if (
                    kind == "engine"
                    and version != row.version
                    and (
                        body is None or (body.settings is None and body.skin_locale_changes is None)
                    )
                ):
                    await _check_references(connection, row.settings, versions)
                if hashes:
                    await resources_db.update_files(
                        connection, row.id, {**row.files, **hashes}, version
                    )
                    if staff:
                        await staff_log.record(
                            context,
                            connection,
                            principal,
                            "resource_files",
                            "resource",
                            _target(row),
                            None,
                            ",".join(sorted(hashes)),
                        )
                if body is not None:
                    await _apply_metadata(context, connection, principal, row, body, version, staff)
                updated = await _load(connection, kind, (body.name if body else None) or name)
                commit_started = True
        except Exception:
            if hashes and not commit_started:
                await resource_files.discard_replaced(
                    context.storage, prefix, hashes, current.files
                )
            raise
        # A rename changes the file lock key. Let orphan cleanup recheck those objects later.
        if hashes and updated.name == name:
            await resource_files.discard_replaced(context.storage, prefix, row.files, updated.files)
    return _present(context, updated)


@router.patch("/{kind}/{name}", response_model=schemas.Resource)
async def edit_resource(
    kind: ResourceKind,
    name: str,
    body: ResourceEdit,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
    expected_id: UUID | None = None,
) -> schemas.Resource:
    """Change a resource's metadata."""
    return await _save_resource(context, principal, kind, name, expected_id, body=body)


@router.put("/{kind}/{name}/files", response_model=schemas.Resource)
async def replace_files(
    kind: ResourceKind,
    name: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
    uploads: Annotated[dict[str, UploadFile | None], Depends(_resource_uploads)],
    expected_id: UUID | None = None,
) -> schemas.Resource:
    """Replace supplied files and move the resource to the current Sonolus version."""
    return await _save_resource(context, principal, kind, name, expected_id, uploads=uploads)


@router.patch("/{kind}/{name}/save", response_model=schemas.Resource)
async def save_resource(
    kind: ResourceKind,
    name: str,
    expected_id: UUID,
    data: Annotated[str, Form()],
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
    uploads: Annotated[dict[str, UploadFile | None], Depends(_resource_uploads)],
) -> schemas.Resource:
    """Save metadata and optional replacement files together for one resource."""
    body = parse_json_form(ResourceEdit, data)
    assert isinstance(body, ResourceEdit)
    return await _save_resource(
        context, principal, kind, name, expected_id, body=body, uploads=uploads
    )


@router.delete("/{kind}/{name}", status_code=204)
async def delete_resource(
    kind: ResourceKind,
    name: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
    expected_id: UUID | None = None,
) -> Response:
    """Delete a non-engine resource and its files, unless an engine uses it.

    Args:
        kind: Resource kind.
        name: Resource name.
        context: App context.
        principal: The caller.
        expected_id: Stable identity of the item shown to the caller.

    Returns:
        Response: Empty response.
    """
    async with (
        context.database.connection() as connection,
        resources_db.holding_files(connection, kind, name),
    ):
        async with transaction(connection):
            await resources_db.lock_catalog(connection)
            row = await _load(connection, kind, name, lock=True)
            staff = _require_manage(context, principal, row)
            _check_identity(row, expected_id)
            if kind == "engine":
                raise bad_request("error.resource.engine_managed_in_repo")
            engines = await resources_db.engines_using(connection, kind, name)
            if engines:
                raise conflict("error.resource.in_use", engines=engines)
            await resources_db.delete_resource(connection, row.id)
            if staff:
                await staff_log.record(
                    context,
                    connection,
                    principal,
                    "resource_delete",
                    "resource",
                    _target(row),
                    row.title,
                    None,
                )
        # still held, so the upload script can't put a new official one here before this is gone
        await context.storage.discard_prefix(resource_files.row_prefix(row))
    return Response(status_code=204)
