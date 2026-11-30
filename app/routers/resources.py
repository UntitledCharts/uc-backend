import json
from typing import Annotated, Any
from uuid import uuid4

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
    SLOTS,
    USER_KINDS,
    ResourceKind,
    check_file,
    default_settings,
    engine_references,
    parse_settings,
)
from app.routers.charts import parse_json_form
from app.services import resource_files, staff_log
from app.services.uploads import read_limited

router = APIRouter(prefix="/v1/resources", tags=["resources"])

NAME_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
Files = Annotated[UploadFile | None, File()]


class NewResource(schemas.Schema):
    """An account's new skin, particle or effect.

    Attributes:
        name: Sonolus item name, unique within the kind and fixed once created.
        title: Title.
        subtitle: Subtitle.
        description: Description.
    """

    name: str = Field(pattern=NAME_PATTERN)
    title: str
    subtitle: str = ""
    description: str = ""


class ResourceEdit(schemas.Schema):
    """Changes to a resource; author and settings are only for official ones.

    Attributes:
        title: New title.
        subtitle: New subtitle.
        description: New description.
        author: New free-text credit, blank clears it.
        settings: New kind-specific settings, replaced as a whole.
    """

    title: str | None = None
    subtitle: str | None = None
    description: str | None = None
    author: str | None = None
    settings: dict[str, Any] | None = None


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
    limit = context.constants.text.max_lengths[field]
    if len(text) > limit:
        raise bad_request("error.text.too_long", field=field, limit=limit)
    return text


async def _read_files(
    context: AppContext, kind: ResourceKind, uploads: dict[str, UploadFile | None], whole: bool
) -> dict[str, bytes]:
    """Read and check uploaded resource files.

    Args:
        context: App context.
        kind: Resource kind.
        uploads: Uploaded file per form field.
        whole: Require every file the kind needs, as for a new resource.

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
    if not files:
        raise bad_request("error.resource.no_files")
    return files


async def _load(
    connection: Connection, kind: ResourceKind, name: str, lock: bool = False
) -> ResourceRow:
    """Fetch a resource or answer 404.

    Args:
        connection: Database connection.
        kind: Resource kind.
        name: Resource name.
        lock: Lock its row until the transaction ends.

    Returns:
        ResourceRow: The resource.
    """
    row = await resources_db.get_resource(connection, kind, name, lock)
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


async def _check_references(connection: Connection, settings: dict[str, Any]) -> None:
    """Refuse engine settings pointing at official resources that don't exist.

    The ones found stay locked until the transaction ends, so a delete waits and then sees the
    engine using them.

    Args:
        connection: Database connection inside a transaction.
        settings: Engine settings.
    """
    for kind, name in engine_references(settings):
        if not await resources_db.official_names(connection, kind, [name], lock=True):
            raise bad_request("error.resource.unknown_reference", kind=kind, name=name)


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
        row = await _load(connection, kind, name)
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
    files = await _read_files(
        context,
        kind,
        {"thumbnail": thumbnail, "data": data_file, "texture": texture, "audio": audio},
        whole=True,
    )
    resource_id = uuid4()
    prefix = resource_files.resource_prefix(kind, body.name, owner.sonolus_id, resource_id)
    hashes = await resource_files.store(context.storage, prefix, kind, files)
    async with context.database.transaction() as connection:
        created = await resources_db.create_resource(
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
        )
        row = await resources_db.get_resource(connection, kind, body.name) if created else None
    if row is None:
        await context.storage.discard_prefix(prefix)
        raise conflict("error.resource.name_taken", kind=kind, name=body.name)
    return _present(context, row)


@router.patch("/{kind}/{name}", response_model=schemas.Resource)
async def edit_resource(
    kind: ResourceKind,
    name: str,
    body: ResourceEdit,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> schemas.Resource:
    """Change a resource's texts, and an official one's author credit or settings.

    Args:
        kind: Resource kind.
        name: Resource name.
        body: The changes.
        context: App context.
        principal: The caller.

    Returns:
        schemas.Resource: The resource after the change.
    """
    async with context.database.transaction() as connection:
        row = await _load(connection, kind, name, lock=True)
        staff = _require_manage(context, principal, row)
        if not row.official and (body.author is not None or body.settings is not None):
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
        if body.settings is not None:
            settings = parse_settings(kind, body.settings)
            if kind == "engine":
                await _check_references(connection, settings)
            changes["settings"] = settings
        changed = {
            column: value for column, value in changes.items() if getattr(row, column) != value
        }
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
        updated = await _load(connection, kind, name)
    return _present(context, updated)


@router.put("/{kind}/{name}/files", response_model=schemas.Resource)
async def replace_files(
    kind: ResourceKind,
    name: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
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
) -> schemas.Resource:
    """Replace some of a resource's files, which also moves it to the current Sonolus version.

    Args:
        kind: Resource kind.
        name: Resource name.
        context: App context.
        principal: The caller.
        thumbnail: Thumbnail PNG.
        data_file: Gzip JSON data of a skin, particle or effect.
        texture: Texture PNG.
        audio: Audio zip.
        play_data: Engine play data.
        watch_data: Engine watch data.
        preview_data: Engine preview data.
        tutorial_data: Engine tutorial data.
        configuration: Engine configuration.
        rom: Engine ROM.

    Returns:
        schemas.Resource: The resource after the change.
    """
    async with context.database.connection() as connection:
        row = await _load(connection, kind, name)
    _require_manage(context, principal, row)
    uploads = {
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
    }
    files = await _read_files(context, kind, uploads, whole=False)
    async with (
        context.database.connection() as connection,
        resources_db.holding_files(connection, kind, name),
    ):
        current = await _load(connection, kind, name)
        if current.id != row.id:
            raise not_found("error.resource.not_found", kind=kind, name=name)
        _require_manage(context, principal, current)
        prefix = resource_files.row_prefix(current)
        hashes = await resource_files.store(context.storage, prefix, kind, files)
        async with transaction(connection):
            locked = await _load(connection, kind, name, lock=True)
            staff = _require_manage(context, principal, locked)
            merged = {**locked.files, **hashes}
            await resources_db.update_files(connection, locked.id, merged, _versions(context)[kind])
            if staff:
                await staff_log.record(
                    context,
                    connection,
                    principal,
                    "resource_files",
                    "resource",
                    _target(locked),
                    None,
                    ",".join(sorted(hashes)),
                )
        await resource_files.discard_replaced(context.storage, prefix, locked.files, merged)
        updated = await _load(connection, kind, name)
    return _present(context, updated)


@router.delete("/{kind}/{name}", status_code=204)
async def delete_resource(
    kind: ResourceKind,
    name: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Delete a resource and its files, unless an official engine uses it.

    Args:
        kind: Resource kind.
        name: Resource name.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    async with (
        context.database.connection() as connection,
        resources_db.holding_files(connection, kind, name),
    ):
        async with transaction(connection):
            row = await _load(connection, kind, name, lock=True)
            staff = _require_manage(context, principal, row)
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
