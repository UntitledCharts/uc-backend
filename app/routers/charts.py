import asyncio
import functools
import json
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal, TypeVar

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from pydantic import Field, ValidationError, model_validator

from app.auth.principal import Principal, auth
from app.context import AppContext, get_context
from app.difficulties import Difficulty
from app.database import accounts as accounts_db
from app.database import charts as charts_db
from app.database import collaborators as collaborators_db
from app.database import leaderboards as leaderboards_db
from app.database import ownership as ownership_db
from app.database import recommendations as recommendations_db
from app.database import reviews as reviews_db
from app.database import social as social_db
from app.database import spotlight as spotlight_db
from app.database import staff_actions as staff_actions_db
from app.database import visibility_changes as visibility_changes_db
from app.database.charts import ChartFilters, Ownership, SortBy
from app.database.core import Connection
from app.errors import ApiError, bad_request, conflict, forbidden, not_found
from app.models import present, schemas
from app.services import (
    audio,
    chart_files,
    conversion_runner,
    interests,
    notify,
    recommendations,
    staff_log,
)
from app.services.chart_access import (
    ChartAccess,
    check_chart_id,
    load_chart,
    require_outranks_owner,
)
from app.services.uploads import read_limited
from app.tag_query import TagExpression, tags_in
from app.tag_query import parse as parse_tag_query
from app.tags import (
    automatic_part,
    automatic_tags,
    combine,
    exclusive_tags,
    manual_part,
    manual_tag_names,
    official_tag_names,
)

router = APIRouter(prefix="/v1/charts", tags=["charts"])

MAX_CHART_TIER = 2
# comma-separated staff tiers, empty for none: 0 not picked, 1 staff pick, 2 Spotlight Chart
ChartTiers = Annotated[str | None, Query(max_length=20)]
ListStatus = Literal["PUBLIC", "PUBLIC_MINE", "UNLISTED", "PRIVATE", "ALL"]
BIGINT_MIN = -(2**63)
BIGINT_MAX = 2**63 - 1

ResultT = TypeVar("ResultT")


class ChartMetadata(schemas.Schema):
    """Chart metadata sent with an upload.

    Attributes:
        rating: Difficulty rating.
        title: Title.
        author: Free-text charter name.
        artists: Artists.
        tags: Official tags; automatic ones are ignored, the server sets those.
        custom_tags: The owner's own tags.
        difficulty: Difficulty name; needed before the chart can go public.
        description: Description.
        status: Visibility to upload the chart with.
        includes_background: Ignored, accepted for compatibility.
        includes_preview: Ignored, accepted for compatibility.
    """

    rating: int
    title: str
    author: str
    artists: str
    tags: list[str] | None = None
    custom_tags: list[str] | None = None
    difficulty: Difficulty | None = None
    description: str | None = None
    status: Literal["PRIVATE", "UNLISTED"] = "PRIVATE"
    includes_background: bool = False
    includes_preview: bool = False


class ChartEdit(schemas.Schema):
    """Changes sent with an edit; only fields present are changed.

    Attributes:
        author: Free-text charter name.
        rating: Difficulty rating; whole numbers unless the caller holds chart.metadata.
        title: Title.
        artists: Artists.
        description: Description; one that's set can be changed but not cleared.
        tags: Official tags, empty to clear them; automatic ones are ignored.
        custom_tags: The owner's own tags, empty to clear them.
        difficulty: Difficulty name, null to clear it while the chart isn't public or scheduled.
        includes_chart: A new chart file is attached.
        includes_jacket: A new jacket is attached.
        includes_audio: New audio is attached.
        includes_preview: A new preview is attached.
        includes_background: A new background is attached.
        delete_background: Remove the background.
    """

    author: str | None = None
    rating: Decimal | None = Field(default=None, allow_inf_nan=False)
    title: str | None = None
    artists: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    custom_tags: list[str] | None = None
    difficulty: Difficulty | None = None
    includes_chart: bool = False
    includes_jacket: bool = False
    includes_audio: bool = False
    includes_preview: bool = False
    includes_background: bool = False
    delete_background: bool = False


class VisibilityBody(schemas.Schema):
    """New visibility, and optionally a new scheduled publish time.

    Attributes:
        status: Visibility.
        publish_at: When an unlisted or private chart goes public, None to cancel its schedule;
            leave it out to keep the schedule as it is.
        force: Skip the preview rule; needs the chart.visibility permission.
        notice: Moderator notice the owner reviews before going public again, None or blank to
            clear it, left out to keep it; needs the chart.visibility permission and a status that
            isn't public.
    """

    status: Literal["PUBLIC", "UNLISTED", "PRIVATE"]
    publish_at: datetime | None = None
    force: bool = False
    notice: str | None = None

    @model_validator(mode="after")
    def _public_has_no_schedule(self) -> "VisibilityBody":
        """Reject a schedule for a chart that goes public right away.

        Returns:
            VisibilityBody: The body.
        """
        if self.status == "PUBLIC" and self.publish_at is not None:
            raise ValueError("a public chart can't be scheduled")
        return self


class VisibilityChange(schemas.Schema):
    """Result of a visibility change.

    Attributes:
        previous_status: Status before.
        status: Status after.
        first_publish: Whether the chart became public for the first time.
        scheduled_publish: Scheduled publish time after the change.
    """

    previous_status: str
    status: str
    first_publish: bool
    scheduled_publish: datetime | None


class ScheduleBody(schemas.Schema):
    """Scheduled publish time.

    Attributes:
        publish_at: When to publish the chart.
        force: Schedule the chart without a preview; needs the chart.visibility permission.
    """

    publish_at: datetime
    force: bool = False


class TierBody(schemas.Schema):
    """New staff tier.

    Attributes:
        tier: 0 not picked, 1 staff pick, 2 Spotlight Chart (needs chart.force_spotlight).
    """

    tier: int = Field(ge=0, le=MAX_CHART_TIER)


class TransferBody(schemas.Schema):
    """Who to offer a chart to.

    Attributes:
        account_id: A collaborator of the chart.
    """

    account_id: str


class ReviewBody(schemas.Schema):
    """A review.

    Attributes:
        note: The reviewer's note, None or empty for none.
    """

    note: str | None = None


def viewer_of(access: ChartAccess) -> schemas.ChartViewer:
    """Describe the viewer's permissions on a chart.

    Args:
        access: Chart access.

    Returns:
        schemas.ChartViewer: The viewer permissions.
    """
    return schemas.ChartViewer(
        is_owner=access.is_owner,
        chart_permissions=sorted(access.chart_permissions),
        staff_permissions=access.staff_permissions(),
    )


def details(context: AppContext, access: ChartAccess) -> schemas.ChartDetails:
    """Build chart details for the viewer.

    Args:
        context: App context.
        access: Chart access.

    Returns:
        schemas.ChartDetails: The details.
    """
    base = present.chart(
        access.chart,
        context.storage,
        show_deleted=access.can_view_hidden or access.is_owner,
        show_notice=access.has_chart_permission("visibility")
        or access.can_view_hidden
        or access.principal.has_permission("chart.visibility"),
    )
    return schemas.ChartDetails(**base.model_dump(), viewer=viewer_of(access))


PREVIEW_LENGTH_SLACK = 0.1
STAFF_EDITABLE_FIELDS = frozenset(
    {"author", "rating", "title", "artists", "description", "tags", "custom_tags", "difficulty"}
)
REVISION_FILES = {
    "chart_file_hash": "chart",
    "music_file_hash": "audio",
    "preview_file_hash": "preview",
    "jacket_file_hash": "jacket",
    "background_file_hash": "background",
}
METADATA_COLUMNS = {
    "chart_author": "charter",
    "rating": "rating",
    "difficulty": "difficulty",
    "title": "title",
    "artists": "artists",
    "description": "description",
    "tags": "tags",
    "custom_tags": "custom_tags",
}


def check_text(
    context: AppContext, values: dict[str, str | None], custom_tags: list[str] | None
) -> None:
    """Enforce text length limits.

    Args:
        context: App context.
        values: Text fields keyed by limit name.
        custom_tags: The owner's own tags, if given.
    """
    limits = context.constants.text
    for field, value in values.items():
        if value is not None and len(value) > limits.max_lengths[field]:
            raise bad_request("error.text.too_long", field=field, limit=limits.max_lengths[field])
    if custom_tags is not None:
        if len(custom_tags) > limits.max_tags:
            raise bad_request("error.text.too_many_tags", limit=limits.max_tags)
        for tag in custom_tags:
            if len(tag) > limits.max_lengths["tag"]:
                raise bad_request(
                    "error.text.too_long", field="tag", limit=limits.max_lengths["tag"]
                )


def revision_changes_of(chart: charts_db.ChartRow, values: dict[str, object]) -> list[str]:
    """List what an edit changes that starts a new revision.

    Args:
        chart: The chart before the edit.
        values: Columns the edit writes.

    Returns:
        list[str]: Any of rating, difficulty, tags, title, artists and the changed file kinds;
            empty when nothing starts a revision.
    """
    changes: list[str] = []
    if "rating" in values and values["rating"] != chart.rating:
        changes.append("rating")
    if "difficulty" in values and values["difficulty"] != chart.difficulty:
        changes.append("difficulty")
    tags = values.get("tags")
    if isinstance(tags, list) and set(tags) != set(chart.tags):
        changes.append("tags")
    for column in ("title", "artists"):
        if column in values and values[column] != getattr(chart, column):
            changes.append(column)
    changes.extend(kind for column, kind in REVISION_FILES.items() if column in values)
    return changes


def check_official_tags(tags: list[str]) -> list[str]:
    """Check chosen official tags, dropping automatic ones the server sets itself.

    Args:
        tags: Tags sent by the client.

    Returns:
        list[str]: The chosen tags without repeats.
    """
    known = official_tag_names()
    manual = manual_tag_names()
    chosen: list[str] = []
    for tag in tags:
        if tag not in known:
            raise bad_request("error.chart.unknown_tag", tag=tag)
        if tag in manual and tag not in chosen:
            chosen.append(tag)
    for tag in chosen:
        clash = next((other for other in exclusive_tags(tag) if other in chosen), None)
        if clash is not None:
            raise bad_request("error.chart.exclusive_tags", tag=tag, other=clash)
    return chosen


def chart_automatic_tags(context: AppContext, seconds: float, dynamic_stages: bool) -> list[str]:
    """Work out the tags the server sets on a chart.

    Args:
        context: App context.
        seconds: Time of the chart's last note.
        dynamic_stages: Whether the chart uses dynamic stage features.

    Returns:
        list[str]: The automatic tags.
    """
    limits = context.constants.charts
    return automatic_tags(
        seconds, dynamic_stages, limits.long_chart_seconds, limits.short_chart_seconds
    )


def read_tag_query(text: str | None) -> TagExpression | None:
    """Parse a tag query parameter.

    Args:
        text: JSON tag expression, None for no tag filter.

    Returns:
        TagExpression | None: The expression.
    """
    if text is None or not text.strip():
        return None
    try:
        expression = parse_tag_query(text)
    except ValueError as error:
        raise bad_request("error.chart.invalid_tag_query", reason=str(error)) from None
    unknown = sorted(tags_in(expression) - official_tag_names())
    if unknown:
        raise bad_request("error.chart.unknown_tag", tag=unknown[0])
    return expression


def check_rating(context: AppContext, rating: Decimal | int) -> None:
    """Enforce rating bounds and precision.

    Args:
        context: App context.
        rating: Rating to check.
    """
    limits = context.constants.rating
    value = Decimal(rating)
    if value < limits.min or value > limits.max:
        raise bad_request("error.chart.rating_out_of_range", min=limits.min, max=limits.max)
    exponent = value.normalize().as_tuple().exponent
    if isinstance(exponent, int) and -exponent > limits.decimal_places:
        raise bad_request("error.chart.rating_precision", decimal_places=limits.decimal_places)


def parse_tiers(value: str | None) -> frozenset[int] | None:
    """Read a comma-separated staff tier filter.

    Args:
        value: Submitted tiers, empty for none, None for any.

    Returns:
        frozenset[int] | None: The tiers, None for no filter.
    """
    if value is None:
        return None
    try:
        tiers = frozenset(int(part) for part in value.split(",") if part.strip())
    except ValueError:
        raise bad_request("error.chart.invalid_tiers") from None
    if any(tier < 0 or tier > MAX_CHART_TIER for tier in tiers):
        raise bad_request("error.chart.invalid_tiers")
    return tiers


def parse_json_form(model: type[schemas.Schema], data: str) -> schemas.Schema:
    """Validate the JSON ``data`` form field.

    Args:
        model: Model to validate into.
        data: Field value.

    Returns:
        schemas.Schema: The parsed model.
    """
    try:
        return model.model_validate_json(data)
    except ValidationError as error:
        fields = [
            {"location": [str(part) for part in item["loc"]], "type": item["type"]}
            for item in error.errors()
        ]
        raise ApiError(422, "error.request.invalid", {"fields": fields}) from None


async def read_upload(context: AppContext, upload: UploadFile, kind: str, field: str) -> bytes:
    """Read an uploaded chart file and check its magic bytes.

    Args:
        context: App context.
        upload: Uploaded file.
        kind: Size limit and type key: jacket, chart, audio, preview or background.
        field: Form field name.

    Returns:
        bytes: File contents.
    """
    data = await read_limited(upload, context.constants.files.max_sizes[kind], field)
    if kind == "jacket" and not chart_files.is_supported_image(data):
        raise bad_request("error.file.invalid_image_type", field=field)
    if kind in ("audio", "preview") and not chart_files.is_mp3(data):
        raise bad_request("error.file.invalid_audio_type", field=field)
    if kind == "background" and not chart_files.is_png(data):
        raise bad_request("error.file.invalid_png", field=field)
    return data


async def convert(
    context: AppContext, request: Request, raw: bytes
) -> conversion_runner.ConvertedChart:
    """Convert an uploaded chart in a child process, giving up when the client disconnects.

    Args:
        context: App context.
        request: Current request.
        raw: Uploaded chart file.

    Returns:
        conversion_runner.ConvertedChart: Level data and chart length.
    """
    return await conversion_runner.convert_chart(context, raw, request.is_disconnected)


async def cancel_all(*tasks: asyncio.Future[Any]) -> None:
    """Cancel tasks and wait until each one has stopped.

    Args:
        *tasks: Tasks to cancel.
    """
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def process_jacket(context: AppContext, data: bytes) -> chart_files.JacketImages:
    """Process a jacket off the event loop.

    Args:
        context: App context.
        data: Uploaded jacket.

    Returns:
        chart_files.JacketImages: The processed images.
    """
    images = context.constants.images
    return await context.run_blocking(
        chart_files.process_jacket, data, images.jacket_size, images.max_pixels
    )


async def run_audio_job(context: AppContext, job: Callable[[], ResultT]) -> ResultT:
    """Run ffmpeg work on the thread pool, holding an audio permit until the work itself stops.

    Args:
        context: App context.
        job: Blocking work to run.

    Returns:
        ResultT: What the work returned.
    """
    loop = asyncio.get_running_loop()
    await context.audio_jobs.acquire()
    try:
        future = context.executor.submit(job)
    except BaseException:
        context.audio_jobs.release()
        raise
    future.add_done_callback(lambda _: loop.call_soon_threadsafe(context.audio_jobs.release))
    return await asyncio.wrap_future(future)


async def process_audio(context: AppContext, data: bytes, preview: bool) -> bytes:
    """Check and re-encode uploaded audio off the event loop, limited per worker.

    Args:
        context: App context.
        data: Uploaded MP3.
        preview: Whether the file is a preview.

    Returns:
        bytes: Constant bitrate MP3 within the bitrate cap.
    """
    job = functools.partial(audio.normalize_mp3, data, context.constants.audio)
    try:
        return await run_audio_job(context, job)
    except audio.AudioRejected as error:
        raise bad_request(error.code, field="preview_file" if preview else "audio_file") from None


async def check_audio_length(context: AppContext, data: bytes, preview: bool) -> None:
    """Reject songs shorter than the minimum length and previews longer than the maximum.

    Args:
        context: App context.
        data: Uploaded MP3.
        preview: Whether the file is a preview.
    """
    constants = context.constants.audio
    field = "preview_file" if preview else "audio_file"
    seconds = await run_audio_job(
        context, functools.partial(audio.duration_seconds, data, constants)
    )
    if seconds is None:
        raise bad_request("error.file.invalid_audio_type", field=field)
    if preview and seconds > constants.max_preview_seconds + PREVIEW_LENGTH_SLACK:
        raise bad_request(
            "error.file.preview_too_long",
            field=field,
            max_seconds=constants.max_preview_seconds,
        )
    if not preview and seconds < constants.min_music_seconds:
        raise bad_request(
            "error.file.audio_too_short",
            field=field,
            min_seconds=constants.min_music_seconds,
        )


async def reserve_cooldown(context: AppContext, sonolus_id: str) -> datetime | None:
    """Start the account's upload cooldown, failing with 429 while one is running.

    Args:
        context: App context.
        sonolus_id: Uploading account id.

    Returns:
        datetime | None: End of the reserved cooldown, or None when nothing was reserved.
    """
    async with context.database.connection() as connection:
        reserved, busy_until = await accounts_db.reserve_upload_cooldown(
            connection, sonolus_id, context.constants.charts.upload_cooldown_seconds
        )
    if busy_until is not None and not context.config.server.debug:
        remaining = max(0, int((busy_until - datetime.now(timezone.utc)).total_seconds()))
        raise ApiError(429, "error.chart.upload_cooldown", {"seconds_remaining": remaining})
    return reserved


async def release_cooldown(context: AppContext, sonolus_id: str, reserved: datetime | None) -> None:
    """Cancel the upload cooldown a failed upload reserved, unless a newer upload replaced it.

    Args:
        context: App context.
        sonolus_id: Uploading account id.
        reserved: End of the reserved cooldown, or None when nothing was reserved.
    """
    if reserved is None:
        return
    async with context.database.connection() as connection:
        await accounts_db.release_upload_cooldown(connection, sonolus_id, reserved)


def as_utc(value: datetime) -> datetime:
    """Treat naive times as UTC.

    Args:
        value: A time.

    Returns:
        datetime: An aware time.
    """
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@router.get("", response_model=schemas.Page[schemas.Chart])
async def list_charts(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
    status: ListStatus = "PUBLIC",
    chart_tiers: ChartTiers = None,
    min_rating: int | None = None,
    max_rating: int | None = None,
    tag_query: str | None = None,
    difficulty: Difficulty | None = None,
    min_likes: Annotated[int | None, Query(ge=0, le=BIGINT_MAX)] = None,
    max_likes: Annotated[int | None, Query(ge=0, le=BIGINT_MAX)] = None,
    min_comments: Annotated[int | None, Query(ge=0, le=BIGINT_MAX)] = None,
    max_comments: Annotated[int | None, Query(ge=0, le=BIGINT_MAX)] = None,
    liked_by: bool = False,
    commented_on: bool = False,
    title_includes: str | None = None,
    description_includes: str | None = None,
    artists_includes: str | None = None,
    author_includes: str | None = None,
    meta_includes: str | None = None,
    owner_handle: Annotated[int | None, Query(ge=BIGINT_MIN, le=BIGINT_MAX)] = None,
    ownership: Ownership = "all",
    following: bool = False,
    sort_by: SortBy = "created_at",
    sort_order: Literal["desc", "asc"] = "desc",
) -> schemas.Page[schemas.Chart]:
    """Search and list charts.

    Args:
        context: App context.
        principal: The caller.
        page: Zero-based page.
        status: PUBLIC, or the PUBLIC_MINE, UNLISTED, PRIVATE or ALL charts the caller owns or
            collaborates on, each with the caller's chart permissions; with owner_handle, staff who
            see hidden charts get that owner's charts of this status.
        chart_tiers: Only these comma-separated staff tiers (0 not picked, 1 staff pick, 2 Spotlight
            Chart), empty for none.
        min_rating: Lowest rating level.
        max_rating: Highest rating level.
        tag_query: JSON official tag expression, such as
            ``{"and": [{"tag": "a"}, {"or": [{"tag": "b"}, {"not": {"tag": "c"}}]}]}``.
        difficulty: Only charts of this difficulty; any difficulty, or none, when left out.
        min_likes: Fewest likes.
        max_likes: Most likes.
        min_comments: Fewest comments.
        max_comments: Most comments.
        liked_by: Only charts the caller liked.
        commented_on: Only charts the caller commented on.
        title_includes: Title substring.
        description_includes: Substring of the description or the custom tags.
        artists_includes: Artists substring.
        author_includes: Substring of ``charter#handle``.
        meta_includes: Substring of title, description, artists, charter, or any tag.
        owner_handle: Only charts of the owner with this handle.
        ownership: For the caller's own lists: all, only owned (mine) or only shared with them
            (others).
        following: Only charts owned by or crediting accounts the caller follows.
        sort_by: Sort key.
        sort_order: Sort direction.

    Returns:
        schemas.Page[schemas.Chart]: The page.
    """
    filters = ChartFilters(
        status=(None if status == "ALL" else ("PUBLIC" if status == "PUBLIC_MINE" else status)),
        chart_tiers=parse_tiers(chart_tiers),
        min_rating=min_rating,
        max_rating=max_rating,
        tag_query=read_tag_query(tag_query),
        difficulty=difficulty,
        min_likes=min_likes,
        max_likes=max_likes,
        min_comments=min_comments,
        max_comments=max_comments,
        title_includes=title_includes,
        description_includes=description_includes,
        artists_includes=artists_includes,
        author_includes=author_includes,
        meta_includes=meta_includes,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    if (
        status != "PUBLIC"
        and owner_handle is not None
        and principal.has_permission("chart.view_hidden")
    ):
        filters.owner_handle = owner_handle
    elif status != "PUBLIC":
        account = principal.require_account()
        if status != "PUBLIC_MINE":
            principal.require_scope("chart:read")
        if owner_handle is not None:
            raise bad_request("error.chart.own_list_with_owner")
        filters.member_id = account.sonolus_id
        filters.ownership = ownership
    elif owner_handle is not None:
        filters.owner_handle = owner_handle
    if liked_by or commented_on:
        account = principal.require_account()
        principal.require_scope("user:read")
        filters.liked_by = account.sonolus_id if liked_by else None
        filters.commented_by = account.sonolus_id if commented_on else None
    follower_id = principal.require_account().sonolus_id if following else None
    if follower_id is not None:
        principal.require_scope("user:read")
    browsing = status == "PUBLIC" and owner_handle is None and not (liked_by or commented_on)
    page_size = context.constants.charts.page_size
    async with context.database.connection() as connection:
        if follower_id is not None:
            filters.followee_ids = await social_db.followee_ids(connection, follower_id)
        if browsing:
            filters.hidden_owners = await social_db.blocked_ids(connection, principal.sonolus_id)
        rows, total = await charts_db.list_charts(
            connection, filters, page, page_size, principal.sonolus_id
        )
        tracked_id = interests.tracked_account(principal)
        if browsing and page == 0 and tracked_id is not None:
            await interests.record_search(
                connection,
                tracked_id,
                context.constants.interests,
                context.constants.rating,
                filters.tag_query,
                min_rating,
                max_rating,
                difficulty,
                filters.chart_tiers,
            )
    return schemas.Page[schemas.Chart](
        items=[present.chart(row, context.storage) for row in rows],
        page=page,
        page_count=present.page_count(total, page_size),
    )


@router.get("/random", response_model=list[schemas.Chart])
async def random_charts(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
    chart_tiers: ChartTiers = None,
) -> list[schemas.Chart]:
    """Pick random public charts.

    Args:
        context: App context.
        principal: The caller.
        chart_tiers: Only these comma-separated staff tiers (0 not picked, 1 staff pick, 2 Spotlight
            Chart), empty for none.

    Returns:
        list[schemas.Chart]: The charts.
    """
    async with context.database.connection() as connection:
        rows = await charts_db.random_charts(
            connection,
            context.constants.charts.random_count,
            context.constants.charts.random_pool_size,
            principal.sonolus_id,
            parse_tiers(chart_tiers),
            await social_db.blocked_ids(connection, principal.sonolus_id),
        )
    return [present.chart(row, context.storage) for row in rows]


async def _for_you(
    context: AppContext, principal: Principal, history: schemas.History | None
) -> list[schemas.Chart]:
    """Pick charts for the caller, from their account or a logged-out browser's history.

    Args:
        context: App context.
        principal: The caller.
        history: Logged-out history, ignored for logged-in accounts.

    Returns:
        list[schemas.Chart]: The charts.
    """
    constants = context.constants
    viewer_id = interests.tracked_account(principal)
    async with context.database.connection() as connection:
        profile: interests.Profile | None = None
        seeds: list[str] = []
        followees: list[str] = []
        if viewer_id is not None:
            profile = await interests.load_profile(connection, viewer_id, constants.interests)
            if profile is not None:
                seeds = await recommendations_db.recently_engaged(
                    connection, viewer_id, recommendations.SEED_CHARTS
                )
            followees = await social_db.followee_ids(connection, viewer_id)
        elif history is not None:
            profile = await interests.history_profile(
                connection, constants.interests, constants.rating, history
            )
            seeds = list(
                dict.fromkeys(
                    reversed(history.chart_ids[-constants.interests.max_history_charts :])
                )
            )
        rows = await recommendations.for_you(
            connection,
            constants.recommendations,
            viewer_id,
            profile,
            seeds,
            followees,
            await social_db.blocked_ids(connection, viewer_id),
        )
    return [present.chart(row, context.storage) for row in rows]


@router.get("/for-you", response_model=list[schemas.Chart])
async def for_you(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> list[schemas.Chart]:
    """Pick public charts for the caller from what they play, like and follow.

    Without an account or interests it falls back to popular and fresh charts.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.Chart]: The charts, best first.
    """
    return await _for_you(context, principal, None)


@router.post("/for-you", response_model=list[schemas.Chart])
async def for_you_from_history(
    body: schemas.History,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> list[schemas.Chart]:
    """Pick public charts for a logged-out browser from the history it keeps on the device.

    Logged-in callers get their account's picks and the history is ignored.

    Args:
        body: The browser's history.
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.Chart]: The charts, best first.
    """
    return await _for_you(context, principal, body)


@router.get("/review-queue", response_model=schemas.Page[schemas.Chart])
async def review_queue(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
    min_rating: int | None = None,
    max_rating: int | None = None,
    tag_query: str | None = None,
    difficulty: Difficulty | None = None,
    chart_tiers: ChartTiers = None,
) -> schemas.Page[schemas.Chart]:
    """List public charts nobody has reviewed yet, oldest publish first.

    Args:
        context: App context.
        principal: The caller.
        page: Zero-based page.
        min_rating: Lowest rating level.
        max_rating: Highest rating level.
        tag_query: JSON official tag expression, as in the chart listing.
        difficulty: Only charts of this difficulty; any difficulty, or none, when left out.
        chart_tiers: Only these comma-separated staff tiers (0 not picked, 1 staff pick, 2 Spotlight
            Chart), empty for none.

    Returns:
        schemas.Page[schemas.Chart]: The page.
    """
    principal.require_permission("chart.review")
    filters = ChartFilters(
        status="PUBLIC",
        unreviewed=True,
        chart_tiers=parse_tiers(chart_tiers),
        min_rating=min_rating,
        max_rating=max_rating,
        tag_query=read_tag_query(tag_query),
        difficulty=difficulty,
        sort_by="published_at",
        sort_order="asc",
    )
    page_size = context.constants.charts.page_size
    async with context.database.connection() as connection:
        rows, total = await charts_db.list_charts(
            connection, filters, page, page_size, principal.sonolus_id
        )
    return schemas.Page[schemas.Chart](
        items=[present.chart(row, context.storage) for row in rows],
        page=page,
        page_count=present.page_count(total, page_size),
    )


@router.post("", status_code=201, response_model=schemas.Chart)
async def upload_chart(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, scope="chart:upload", banned=False))
    ],
    request: Request,
    data: Annotated[str, Form()],
    jacket_image: Annotated[UploadFile, File()],
    chart_file: Annotated[UploadFile, File()],
    audio_file: Annotated[UploadFile, File()],
    preview_file: Annotated[UploadFile | None, File()] = None,
    background_image: Annotated[UploadFile | None, File()] = None,
) -> schemas.Chart:
    """Upload a new private chart.

    Args:
        context: App context.
        principal: The caller.
        request: Current request.
        data: JSON chart metadata.
        jacket_image: Jacket image.
        chart_file: Chart file in any supported format.
        audio_file: MP3 audio.
        preview_file: MP3 preview.
        background_image: PNG background.

    Returns:
        schemas.Chart: The new chart.
    """
    account = principal.require_account()
    metadata = parse_json_form(ChartMetadata, data)
    assert isinstance(metadata, ChartMetadata)
    if not (metadata.description or "").strip():
        raise bad_request("error.chart.field_required", field="description")
    check_text(
        context,
        {
            "description": metadata.description,
            "artists": metadata.artists,
            "title": metadata.title,
            "author": metadata.author,
        },
        metadata.custom_tags,
    )
    chosen_tags = check_official_tags(metadata.tags or [])
    check_rating(context, metadata.rating)
    jacket_raw = await read_upload(context, jacket_image, "jacket", "jacket_image")
    chart_raw = await read_upload(context, chart_file, "chart", "chart_file")
    audio_raw = await read_upload(context, audio_file, "audio", "audio_file")
    await check_audio_length(context, audio_raw, False)
    preview_raw = (
        await read_upload(context, preview_file, "preview", "preview_file")
        if preview_file
        else None
    )
    if preview_raw is not None:
        await check_audio_length(context, preview_raw, True)
    background_raw = (
        await read_upload(context, background_image, "background", "background_image")
        if background_image
        else None
    )
    cooldown = await reserve_cooldown(context, account.sonolus_id)
    chart_id = uuid.uuid4().hex
    uploaded: list[str] = []
    try:
        conversion = asyncio.ensure_future(convert(context, request, chart_raw))
        jacket_job = asyncio.ensure_future(process_jacket(context, jacket_raw))
        audio_job = asyncio.ensure_future(process_audio(context, audio_raw, False))
        try:
            converted, jacket, music = await asyncio.gather(conversion, jacket_job, audio_job)
        except BaseException:
            await cancel_all(conversion, jacket_job, audio_job)
            raise
        files = {
            "jacket_file_hash": (jacket.jacket, "image/png"),
            "background_v1_file_hash": (jacket.background_v1, "image/png"),
            "background_v3_file_hash": (jacket.background_v3, "image/png"),
            "chart_file_hash": (converted.level_data, "application/gzip"),
            "music_file_hash": (music, "audio/mpeg"),
        }
        if preview_raw is not None:
            files["preview_file_hash"] = (
                await process_audio(context, preview_raw, True),
                "audio/mpeg",
            )
        if background_raw is not None:
            files["background_file_hash"] = (background_raw, "image/png")
        hashes = {column: chart_files.sha1(content) for column, (content, _) in files.items()}
        prefix = f"{account.sonolus_id}/{chart_id}/"
        unique = {
            hashes[column]: (content, content_type)
            for column, (content, content_type) in files.items()
        }
        uploaded = [prefix + file_hash for file_hash in unique]
        await context.storage.put_many(
            [
                (prefix + file_hash, content, content_type)
                for file_hash, (content, content_type) in unique.items()
            ]
        )
        async with context.database.transaction() as connection:
            await charts_db.create_chart(
                connection,
                {
                    "id": chart_id,
                    "author": account.sonolus_id,
                    "storage_owner": account.sonolus_id,
                    "rating": Decimal(metadata.rating),
                    "description": metadata.description,
                    "chart_author": metadata.author,
                    "title": metadata.title,
                    "artists": metadata.artists,
                    "tags": combine(
                        chosen_tags,
                        chart_automatic_tags(context, converted.seconds, converted.dynamic_stages),
                    ),
                    "custom_tags": metadata.custom_tags or [],
                    "difficulty": metadata.difficulty,
                    "chart_seconds": converted.seconds,
                    **hashes,
                },
                metadata.status,
            )
            await reviews_db.add_first_revision(connection, chart_id)
            row = await charts_db.get_chart(connection, chart_id, account.sonolus_id)
            assert row is not None
            own = interests.own_chart_activity(
                context.constants.interests.weights.own_chart,
                chosen_tags,
                Decimal(metadata.rating),
                metadata.difficulty,
            )
            if own is not None and interests.tracked_account(principal) is not None:
                await interests.record_activity(
                    connection, account.sonolus_id, own, context.constants.interests
                )
    except BaseException:
        await release_cooldown(context, account.sonolus_id, cooldown)
        if uploaded:
            await context.storage.discard_keys(uploaded)
        raise
    context.discord.new_upload(
        present.discord_chart(row, context.storage),
        f"{account.sonolus_username}#{account.sonolus_handle}",
    )
    return present.chart(row, context.storage, show_deleted=True)


@router.get("/{chart_id}", response_model=schemas.ChartDetails)
async def get_chart(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
    is_preview: bool = False,
) -> schemas.ChartDetails:
    """Return a chart with the viewer's permissions.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.
        is_preview: Don't count this as opening the chart.

    Returns:
        schemas.ChartDetails: The chart.
    """
    async with context.database.connection() as connection:
        access = await load_chart(connection, principal, chart_id)
        tracked_id = interests.tracked_account(principal)
        if tracked_id is not None and not is_preview and not access.chart.hidden:
            await interests.record_chart(
                connection, tracked_id, access.chart, "open", context.constants.interests
            )
    return details(context, access)


@router.patch("/{chart_id}", response_model=schemas.ChartDetails)
async def edit_chart(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, banned=False))],
    request: Request,
    data: Annotated[str, Form()],
    jacket_image: Annotated[UploadFile | None, File()] = None,
    chart_file: Annotated[UploadFile | None, File()] = None,
    audio_file: Annotated[UploadFile | None, File()] = None,
    preview_file: Annotated[UploadFile | None, File()] = None,
    background_image: Annotated[UploadFile | None, File()] = None,
) -> schemas.ChartDetails:
    """Edit a chart's metadata and files.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.
        request: Current request.
        data: JSON changes; only fields present are changed.
        jacket_image: New jacket.
        chart_file: New chart file.
        audio_file: New MP3 audio.
        preview_file: New MP3 preview.
        background_image: New PNG background.

    Returns:
        schemas.ChartDetails: The edited chart.
    """
    edit = parse_json_form(ChartEdit, data)
    assert isinstance(edit, ChartEdit)
    sent = edit.model_fields_set
    metadata_fields = {
        "author",
        "rating",
        "title",
        "artists",
        "description",
        "tags",
        "custom_tags",
        "difficulty",
    } & sent
    file_flags = {
        "chart": (edit.includes_chart, chart_file),
        "jacket": (edit.includes_jacket, jacket_image),
        "audio": (edit.includes_audio, audio_file),
        "preview": (edit.includes_preview, preview_file),
        "background": (edit.includes_background, background_image),
    }
    for name, (included, upload) in file_flags.items():
        if upload is not None and not included:
            raise bad_request("error.chart.unexpected_file", file=name)
        if included and upload is None:
            raise bad_request("error.chart.missing_file", file=name)
    if edit.delete_background and edit.includes_background:
        raise bad_request("error.chart.delete_and_include")
    changes_files = any(included for included, _ in file_flags.values()) or edit.delete_background
    if not metadata_fields and not changes_files:
        raise bad_request("error.chart.nothing_to_edit")
    if metadata_fields:
        principal.require_scope("chart:metadata")
    if changes_files:
        principal.require_scope("chart:edit")
    check_text(
        context,
        {
            "description": edit.description if "description" in sent else None,
            "artists": edit.artists,
            "title": edit.title,
            "author": edit.author,
        },
        edit.custom_tags if "custom_tags" in sent else None,
    )
    chosen_tags = check_official_tags(edit.tags or []) if "tags" in sent else None
    if "rating" in sent and edit.rating is not None:
        try:
            check_rating(context, edit.rating)
        except InvalidOperation:
            raise bad_request("error.chart.rating_out_of_range") from None
        if not principal.has_permission("chart.metadata") and edit.rating % 1 != 0:
            raise bad_request("error.chart.rating_precision", decimal_places=0)
    for required in ("author", "title", "artists", "rating"):
        if required in sent and getattr(edit, required) is None:
            raise bad_request("error.chart.field_required", field=required)

    async with context.database.connection() as connection:
        access = await load_chart(connection, principal, chart_id)
        if access.chart.deleted_at is not None:
            raise not_found("error.chart.not_found")
        staff_edit = False
        if metadata_fields and not access.has_chart_permission("edit.metadata"):
            if not (
                metadata_fields <= STAFF_EDITABLE_FIELDS
                and principal.has_permission("chart.metadata")
            ):
                raise forbidden("error.chart.permission_required", permission="edit.metadata")
            staff_edit = True
        if changes_files and not access.has_chart_permission("edit.files"):
            raise forbidden("error.chart.permission_required", permission="edit.files")
        if staff_edit:
            await require_outranks_owner(connection, access)
    clears_difficulty = "difficulty" in sent and edit.difficulty is None
    if clears_difficulty and (
        access.chart.status == "PUBLIC" or access.chart.scheduled_publish is not None
    ):
        raise conflict("error.chart.difficulty_required")
    if "description" in sent and not (edit.description or "").strip() and access.chart.description:
        raise bad_request("error.chart.field_required", field="description")
    chart = access.chart

    reads = {
        "jacket": (jacket_image, "jacket_image"),
        "chart": (chart_file, "chart_file"),
        "audio": (audio_file, "audio_file"),
        "preview": (preview_file, "preview_file"),
        "background": (background_image, "background_image"),
    }
    raw_files: dict[str, bytes] = {}
    for kind, (upload, field) in reads.items():
        if upload is not None:
            raw_files[kind] = await read_upload(context, upload, kind, field)

    if "audio" in raw_files:
        await check_audio_length(context, raw_files["audio"], False)
    if "preview" in raw_files:
        await check_audio_length(context, raw_files["preview"], True)
    editor_id = principal.require_account().sonolus_id
    cooldown = await reserve_cooldown(context, editor_id) if raw_files else None
    current = {column: getattr(chart, column) for column in charts_db.FILE_COLUMNS}
    prefix = f"{chart.storage_owner}/{chart.id}/"
    uploaded: list[str] = []
    try:
        new_files: dict[str, tuple[bytes, str]] = {}
        chart_seconds: float | None = None
        converted_tags: list[str] | None = None
        if "chart" in raw_files:
            converted = await convert(context, request, raw_files["chart"])
            if chart.status == "PUBLIC" or chart.scheduled_publish is not None:
                require_public_length(context, converted.seconds)
            new_files["chart_file_hash"] = (converted.level_data, "application/gzip")
            chart_seconds = converted.seconds
            converted_tags = chart_automatic_tags(
                context, converted.seconds, converted.dynamic_stages
            )
        if "jacket" in raw_files:
            jacket = await process_jacket(context, raw_files["jacket"])
            new_files["jacket_file_hash"] = (jacket.jacket, "image/png")
            new_files["background_v1_file_hash"] = (jacket.background_v1, "image/png")
            new_files["background_v3_file_hash"] = (jacket.background_v3, "image/png")
        if "audio" in raw_files:
            new_files["music_file_hash"] = (
                await process_audio(context, raw_files["audio"], False),
                "audio/mpeg",
            )
        if "preview" in raw_files:
            new_files["preview_file_hash"] = (
                await process_audio(context, raw_files["preview"], True),
                "audio/mpeg",
            )
        if "background" in raw_files:
            new_files["background_file_hash"] = (raw_files["background"], "image/png")

        file_hashes = {
            column: chart_files.sha1(content) for column, (content, _) in new_files.items()
        }
        new_hashes: dict[str, str | None] = dict(file_hashes)
        if edit.delete_background:
            new_hashes["background_file_hash"] = None
        after = {**current, **new_hashes}
        to_upload = {
            file_hashes[column]: new_files[column]
            for column in new_files
            if file_hashes[column] != current.get(column)
        }
        uploaded = [
            prefix + file_hash for file_hash in to_upload if file_hash not in current.values()
        ]
        await context.storage.put_many(
            [
                (prefix + file_hash, content, content_type)
                for file_hash, (content, content_type) in to_upload.items()
            ]
        )

        values: dict[str, object] = {}
        if "author" in sent:
            values["chart_author"] = edit.author
        if "title" in sent:
            values["title"] = edit.title
        if "artists" in sent:
            values["artists"] = edit.artists
        if "rating" in sent:
            values["rating"] = edit.rating or Decimal(0)
        if "difficulty" in sent:
            values["difficulty"] = edit.difficulty
        if "description" in sent:
            values["description"] = (
                edit.description if edit.description and edit.description.strip() else None
            )
        if "custom_tags" in sent:
            values["custom_tags"] = edit.custom_tags or []
        if chart_seconds is not None:
            values["chart_seconds"] = chart_seconds
        values.update(
            {column: value for column, value in new_hashes.items() if value != current.get(column)}
        )
        gameplay_changed = any(
            new_hashes.get(column, current[column]) != current[column]
            for column in ("chart_file_hash", "music_file_hash")
        )
        async with context.database.transaction() as connection:
            state = await charts_db.lock_publish_state(connection, chart.id)
            locked = await charts_db.get_chart(connection, chart.id)
            if state is None or locked is None:
                raise not_found("error.chart.not_found")
            tags = combine(
                manual_part(locked.tags) if chosen_tags is None else chosen_tags,
                automatic_part(locked.tags) if converted_tags is None else converted_tags,
            )
            if tags != locked.tags:
                values["tags"] = tags
            if (chart_seconds is not None or clears_difficulty) and (
                state.status == "PUBLIC" or state.scheduled_publish is not None
            ):
                if clears_difficulty:
                    raise conflict("error.chart.difficulty_required")
                if chart_seconds is not None:
                    require_public_length(context, chart_seconds)
            revision_changes = revision_changes_of(
                locked,
                {column: value for column, value in values.items() if column in REVISION_FILES}
                if staff_edit
                else values,
            )
            staff_changes = {
                column: (getattr(locked, attribute), values[column])
                for column, attribute in METADATA_COLUMNS.items()
                if staff_edit and column in values and values[column] != getattr(locked, attribute)
            }
            await charts_db.update_chart(connection, chart.id, values)
            own = interests.own_chart_activity(
                context.constants.interests.weights.own_chart,
                [tag for tag in chosen_tags or [] if tag not in locked.tags],
                edit.rating if "rating" in sent and edit.rating != locked.rating else None,
                edit.difficulty
                if "difficulty" in sent and edit.difficulty != locked.difficulty
                else None,
            )
            if own is not None and not staff_edit and interests.tracked_account(principal):
                await interests.record_activity(
                    connection, editor_id, own, context.constants.interests
                )
            if gameplay_changed:
                await leaderboards_db.delete_chart_records(connection, chart.id)
            if revision_changes:
                await reviews_db.add_revision(connection, chart.id, revision_changes)
            if staff_changes:
                await staff_log.record(
                    context,
                    connection,
                    principal,
                    "edit_metadata",
                    "chart",
                    chart.id,
                    json.dumps(
                        {column: old for column, (old, _) in staff_changes.items()}, default=str
                    ),
                    json.dumps(
                        {column: new for column, (_, new) in staff_changes.items()}, default=str
                    ),
                )
                await notify.send(
                    connection,
                    principal.sonolus_id,
                    locked.author,
                    "chart_metadata",
                    {
                        "chart": values.get("title", locked.title),
                        "chart_id": chart.id,
                        "fields": [METADATA_COLUMNS[column] for column in staff_changes],
                    },
                )
    except BaseException:
        await release_cooldown(context, editor_id, cooldown)
        if uploaded:
            await context.storage.discard_keys(uploaded)
        raise
    still_used = {value for value in after.values() if value}
    stale = [prefix + value for value in current.values() if value and value not in still_used]
    await context.storage.discard_keys(stale)
    if gameplay_changed:
        await context.storage.discard_prefix(prefix + "replays/")
    async with context.database.connection() as connection:
        refreshed = await load_chart(connection, principal, chart_id)
    return details(context, refreshed)


@router.delete("/{chart_id}", status_code=204)
async def delete_chart(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(scope="chart:delete", banned=False))],
    instant: bool = False,
) -> Response:
    """Delete a chart; it is purged after the grace period unless restored.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.
        instant: Purge immediately, skipping the grace period; needs chart.hard_delete.

    Returns:
        Response: Empty response.
    """
    if instant:
        principal.require_permission("chart.hard_delete")
    storage_owner: str | None = None
    async with context.database.transaction() as connection:
        await collaborators_db.lock_chart_members(connection, chart_id)
        access = await load_chart(connection, principal, chart_id)
        if not access.is_owner:
            principal.require_permission("chart.delete")
            await require_outranks_owner(connection, access)
        if instant:
            deleted, storage_owner = await charts_db.hard_delete(connection, chart_id)
            if not deleted:
                raise not_found("error.chart.not_found")
            await staff_log.record(
                context,
                connection,
                principal,
                "chart_purge",
                "chart",
                chart_id,
                json.dumps({"title": access.chart.title, "owner": access.chart.author}),
                None,
            )
            if not access.is_owner:
                await notify.send(
                    connection,
                    principal.sonolus_id,
                    access.chart.author,
                    "chart_deleted",
                    {"chart": access.chart.title},
                )
        elif await charts_db.soft_delete(connection, chart_id) is not None and not access.is_owner:
            await staff_log.record(
                context,
                connection,
                principal,
                "delete",
                "chart",
                chart_id,
                None,
                "soft_deleted",
            )
            await notify.send(
                connection,
                principal.sonolus_id,
                access.chart.author,
                "chart_deleted",
                {"chart": access.chart.title, "chart_id": chart_id},
            )
    if storage_owner:
        await context.storage.discard_prefix(f"{storage_owner}/{chart_id}/")
    return Response(status_code=204)


@router.post("/{chart_id}/restore", status_code=204)
async def restore_chart(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Restore a deleted chart.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("chart.restore")
    async with context.database.transaction() as connection:
        access = await load_chart(connection, principal, chart_id, allow_hidden=True)
        await require_outranks_owner(connection, access)
        if not await charts_db.restore(connection, chart_id):
            raise not_found("error.chart.not_deleted")
        await staff_log.record(
            context,
            connection,
            principal,
            "undelete",
            "chart",
            chart_id,
            "soft_deleted",
            None,
        )
    return Response(status_code=204)


async def _visibility_access(
    context: AppContext, principal: Principal, chart_id: str
) -> ChartAccess:
    """Load a chart the caller may change the visibility or schedule of.

    Args:
        context: App context.
        principal: The caller.
        chart_id: Chart id.

    Returns:
        ChartAccess: The chart access.
    """
    async with context.database.connection() as connection:
        access = await load_chart(connection, principal, chart_id)
        if not access.has_chart_permission("visibility"):
            principal.require_permission("chart.visibility")
            await require_outranks_owner(connection, access)
    return access


def _acting_as_staff(access: ChartAccess) -> bool:
    """Whether the caller changes the chart through staff power.

    Args:
        access: Chart access.

    Returns:
        bool: True when not owner or a collaborator with the visibility permission.
    """
    return not access.has_chart_permission("visibility")


def require_public_length(context: AppContext, seconds: float) -> None:
    """Reject a chart too short to be public.

    Args:
        context: App context.
        seconds: Time of the last note in seconds.
    """
    minimum = context.constants.charts.min_public_chart_seconds
    if seconds < minimum:
        raise conflict("error.chart.too_short", seconds=round(seconds, 2), min_seconds=minimum)


def require_publishable(context: AppContext, state: charts_db.PublishState) -> None:
    """Recheck, under the row lock, the rules a concurrent edit could break before publishing.

    Args:
        context: App context.
        state: The chart's locked publish state.
    """
    require_public_length(context, state.chart_seconds)
    if state.difficulty is None:
        raise conflict("error.chart.difficulty_required")


async def _check_public_rules(
    context: AppContext,
    principal: Principal,
    access: ChartAccess,
    force: bool,
) -> bool:
    """Require a long enough chart, a difficulty and a preview before a chart goes or is scheduled public.

    Args:
        context: App context.
        principal: The caller.
        access: Chart access.
        force: Whether the caller asked to skip the preview rule; the length and difficulty rules
            can't be skipped.

    Returns:
        bool: Whether a missing preview was skipped by force.
    """
    require_public_length(context, access.chart.chart_seconds)
    if access.chart.difficulty is None:
        raise conflict("error.chart.difficulty_required")
    if access.chart.preview_file_hash is not None:
        return False
    if not force:
        raise conflict("error.chart.preview_required")
    principal.require_permission("chart.visibility")
    return True


@router.put("/{chart_id}/visibility", response_model=VisibilityChange)
async def set_visibility(
    chart_id: str,
    body: VisibilityBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(scope="chart:visibility", banned=False))],
) -> VisibilityChange:
    """Change a chart's visibility and, in the same transaction, its scheduled publish.

    Args:
        chart_id: Chart id.
        body: New visibility.
        context: App context.
        principal: The caller.

    Returns:
        VisibilityChange: What changed.
    """
    access = await _visibility_access(context, principal, chart_id)
    if access.chart.deleted_at is not None and not principal.has_permission("chart.visibility"):
        raise not_found("error.chart.not_found")
    reschedule = "publish_at" in body.model_fields_set and body.status != "PUBLIC"
    publish_at = as_utc(body.publish_at) if reschedule and body.publish_at else None
    sets_notice = "notice" in body.model_fields_set
    notice = body.notice.strip() if body.notice and body.notice.strip() else None
    if sets_notice:
        principal.require_permission("chart.visibility")
        if body.status == "PUBLIC":
            raise bad_request("error.chart.notice_not_public")
        check_text(context, {"notice": notice}, None)
    forced = (
        (body.status == "PUBLIC" and access.chart.status != "PUBLIC") or publish_at is not None
    ) and await _check_public_rules(context, principal, access, body.force)
    schedule: tuple[datetime | None, datetime | None] | None = None
    # writing a notice always takes staff power, even for a collaborator who can change visibility
    by_staff = forced or sets_notice or _acting_as_staff(access)
    async with context.database.transaction() as connection:
        state = await charts_db.lock_publish_state(connection, chart_id)
        if state is None:
            raise not_found("error.chart.not_found")
        if (body.status == "PUBLIC" and state.status != "PUBLIC") or publish_at is not None:
            require_publishable(context, state)
        change = await charts_db.set_status(
            connection, chart_id, body.status, context.constants.notifications.release_delay_seconds
        )
        if change is None:
            raise not_found("error.chart.not_found")
        if change.previous_scheduled_publish is not None:
            schedule = (change.previous_scheduled_publish, None)
        elif reschedule:
            _, previous = await charts_db.set_scheduled_publish(
                connection,
                chart_id,
                publish_at,
                context.constants.notifications.release_delay_seconds,
            )
            if previous != publish_at:
                schedule = (previous, publish_at)
        if by_staff:
            if change.previous_status != change.status:
                await staff_log.record(
                    context,
                    connection,
                    principal,
                    "visibility_change",
                    "chart",
                    chart_id,
                    change.previous_status,
                    change.status,
                )
            if schedule is not None:
                await staff_log.record(
                    context,
                    connection,
                    principal,
                    "schedule_change",
                    "chart",
                    chart_id,
                    schedule[0].isoformat() if schedule[0] else None,
                    schedule[1].isoformat() if schedule[1] else None,
                )
        notice_changed = False
        if sets_notice:
            previous_notice = await charts_db.set_notice(connection, chart_id, notice)
            notice_changed = previous_notice != notice
            if notice_changed:
                await staff_log.record(
                    context,
                    connection,
                    principal,
                    "notice",
                    "chart",
                    chart_id,
                    previous_notice,
                    notice,
                )
        if change.previous_status != change.status or notice_changed:
            await visibility_changes_db.record_status_change(
                connection,
                chart_id,
                change.previous_status,
                change.status,
                principal.sonolus_id,
                principal.is_admin_key,
                by_staff,
                notice if sets_notice else None,
            )
        if (
            by_staff
            and change.status != "PUBLIC"
            and (change.previous_status != change.status or notice_changed)
        ):
            current_notice = notice if sets_notice else state.notice
            await notify.send(
                connection,
                principal.sonolus_id,
                access.chart.author,
                "chart_visibility",
                {
                    "chart": access.chart.title,
                    "chart_id": chart_id,
                    "status": change.status,
                    **({"notice": current_notice} if current_notice else {}),
                },
            )
        if schedule is not None:
            await visibility_changes_db.record_schedule_change(
                connection,
                chart_id,
                schedule[0],
                schedule[1],
                principal.sonolus_id,
                principal.is_admin_key,
                by_staff,
            )
    chart_summary = present.discord_chart(access.chart, context.storage)
    actor = staff_log.actor_label(principal)
    if change.previous_status != change.status:
        context.discord.visibility_changed(
            chart_summary, change.previous_status, change.status, actor
        )
    if schedule is not None:
        context.discord.schedule_changed(
            chart_summary, int(schedule[1].timestamp()) if schedule[1] else None, actor
        )
    if change.first_publish:
        context.discord.first_publish(chart_summary)
    if change.status == "PUBLIC":
        scheduled = None
    elif reschedule:
        scheduled = publish_at
    else:
        scheduled = access.chart.scheduled_publish
    return VisibilityChange(
        previous_status=change.previous_status,
        status=change.status,
        first_publish=change.first_publish,
        scheduled_publish=scheduled,
    )


@router.get("/{chart_id}/schedule", response_model=schemas.ScheduledChart)
async def get_schedule(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> schemas.ScheduledChart:
    """Return public data of a chart waiting to be published.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        schemas.ScheduledChart: The chart.
    """
    check_chart_id(chart_id)
    async with context.database.connection() as connection:
        chart = await charts_db.get_chart(connection, chart_id)
    if chart is None or chart.scheduled_publish is None or chart.hidden:
        raise not_found("error.chart.not_scheduled")
    files = present.chart_files(chart, context.storage)
    return schemas.ScheduledChart(
        id=chart.id,
        title=chart.title,
        artists=chart.artists,
        charter=chart.charter,
        owner=schemas.AccountSummary(
            id=chart.author, handle=chart.author_handle, username=chart.author_username
        ),
        rating=chart.rating,
        jacket=files.jacket,
        background=files.background,
        background_v3=files.background_v3,
        scheduled_publish=chart.scheduled_publish,
    )


@router.put("/{chart_id}/schedule", status_code=204)
async def set_schedule(
    chart_id: str,
    body: ScheduleBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(scope="chart:visibility", banned=False))],
) -> Response:
    """Schedule a chart to become public.

    Args:
        chart_id: Chart id.
        body: Publish time.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    access = await _visibility_access(context, principal, chart_id)
    if access.chart.status == "PUBLIC":
        raise bad_request("error.chart.already_public")
    forced = await _check_public_rules(context, principal, access, body.force)
    publish_at = as_utc(body.publish_at)
    async with context.database.transaction() as connection:
        state = await charts_db.lock_publish_state(connection, chart_id)
        if state is None:
            raise not_found("error.chart.not_found")
        if state.status == "PUBLIC":
            raise bad_request("error.chart.already_public")
        require_publishable(context, state)
        _, previous = await charts_db.set_scheduled_publish(
            connection, chart_id, publish_at, context.constants.notifications.release_delay_seconds
        )
        if previous != publish_at:
            await visibility_changes_db.record_schedule_change(
                connection,
                chart_id,
                previous,
                publish_at,
                principal.sonolus_id,
                principal.is_admin_key,
                forced or _acting_as_staff(access),
            )
        if forced or _acting_as_staff(access):
            await staff_log.record(
                context,
                connection,
                principal,
                "schedule_change",
                "chart",
                chart_id,
                previous.isoformat() if previous else None,
                publish_at.isoformat(),
            )
    context.discord.schedule_changed(
        present.discord_chart(access.chart, context.storage),
        int(publish_at.timestamp()),
        staff_log.actor_label(principal),
    )
    return Response(status_code=204)


@router.delete("/{chart_id}/schedule", status_code=204)
async def cancel_schedule(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(scope="chart:visibility", banned=False))],
) -> Response:
    """Cancel a chart's scheduled publish.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    access = await _visibility_access(context, principal, chart_id)
    if access.chart.scheduled_publish is None:
        raise not_found("error.chart.not_scheduled")
    async with context.database.transaction() as connection:
        _, previous = await charts_db.set_scheduled_publish(
            connection, chart_id, None, context.constants.notifications.release_delay_seconds
        )
        if previous is not None:
            await visibility_changes_db.record_schedule_change(
                connection,
                chart_id,
                previous,
                None,
                principal.sonolus_id,
                principal.is_admin_key,
                _acting_as_staff(access),
            )
        if _acting_as_staff(access):
            await staff_log.record(
                context,
                connection,
                principal,
                "schedule_change",
                "chart",
                chart_id,
                previous.isoformat() if previous else None,
                None,
            )
    context.discord.schedule_changed(
        present.discord_chart(access.chart, context.storage),
        None,
        staff_log.actor_label(principal),
    )
    return Response(status_code=204)


@router.put("/{chart_id}/tier", status_code=204)
async def set_chart_tier(
    chart_id: str,
    body: TierBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Set a chart's staff tier.

    A Spotlight Chart only leaves Spotlight through removal nominations, or forced by
    chart.force_spotlight, which clears its nominations like a removal does.

    Args:
        chart_id: Chart id.
        body: New tier.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("chart.tier")
    if body.tier >= charts_db.SPOTLIGHT_TIER:
        principal.require_permission("chart.force_spotlight")
    async with context.database.transaction() as connection:
        access = await load_chart(connection, principal, chart_id)
        await require_outranks_owner(connection, access)
        previous = await charts_db.lock_chart_tier(connection, chart_id)
        if previous is None:
            raise not_found("error.chart.not_found")
        leaves_spotlight = previous >= charts_db.SPOTLIGHT_TIER > body.tier
        if leaves_spotlight and not principal.has_permission("chart.force_spotlight"):
            raise conflict("error.chart.spotlight_locked")
        await charts_db.set_chart_tier(connection, chart_id, body.tier)
        if leaves_spotlight:
            await spotlight_db.clear_nominations(connection, chart_id)
        await staff_log.record(
            context,
            connection,
            principal,
            "chart_tier",
            "chart",
            chart_id,
            str(previous),
            str(body.tier),
        )
        if body.tier >= 1 and previous == 0:
            await notify.send(
                connection,
                principal.sonolus_id,
                access.chart.author,
                "staff_pick",
                {"chart": access.chart.title, "chart_id": chart_id},
            )
    if body.tier >= charts_db.SPOTLIGHT_TIER > previous:
        context.discord.spotlight(present.discord_chart(access.chart, context.storage))
    elif body.tier >= 1 and previous == 0:
        context.discord.staff_pick(present.discord_chart(access.chart, context.storage))
    return Response(status_code=204)


@router.put("/{chart_id}/like", status_code=204)
async def like_chart(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="chart:like", banned=False))],
) -> Response:
    """Like a chart.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        access = await load_chart(connection, principal, chart_id)
        added = await charts_db.add_like(connection, chart_id, account.sonolus_id)
        tracked_id = interests.tracked_account(principal)
        if added and tracked_id is not None and not access.chart.hidden:
            await interests.record_chart(
                connection, tracked_id, access.chart, "like", context.constants.interests
            )
    return Response(status_code=204)


@router.delete("/{chart_id}/like", status_code=204)
async def unlike_chart(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="chart:like", banned=False))],
) -> Response:
    """Remove a like from a chart.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        await load_chart(connection, principal, chart_id)
        await charts_db.remove_like(connection, chart_id, account.sonolus_id)
    return Response(status_code=204)


def scale_trend(values: list[int]) -> list[int]:
    """Scale running totals to 1-100.

    Args:
        values: Running totals.

    Returns:
        list[int]: Scaled values; a flat series is all 1.
    """
    low, high = min(values), max(values)
    if high == low:
        return [1 for _ in values]
    return [int(1 + 99 * (value - low) / (high - low)) for value in values]


@router.get("/{chart_id}/trends", response_model=schemas.Trends)
async def get_trends(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> schemas.Trends:
    """Return a chart's seven-day like and comment trends.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        schemas.Trends: The trends.
    """
    async with context.database.connection() as connection:
        await load_chart(connection, principal, chart_id)
        likes = await charts_db.like_trend(connection, chart_id)
        comments = await charts_db.comment_trend(connection, chart_id)
    return schemas.Trends(likes=scale_trend(likes), comments=scale_trend(comments))


async def load_reviewable(
    connection: Connection, principal: Principal, chart_id: str
) -> ChartAccess:
    """Load a chart a reviewer acts on, refusing charts that can't be reviewed.

    Args:
        connection: Database connection.
        principal: The reviewer.
        chart_id: Chart id.

    Returns:
        ChartAccess: The chart access.
    """
    principal.require_permission("chart.review")
    access = await load_chart(connection, principal, chart_id)
    if access.chart.deleted_at is not None or access.chart.status != "PUBLIC":
        raise conflict("error.chart.not_public")
    return access


@router.put("/{chart_id}/review", status_code=204)
async def review_chart(
    chart_id: str,
    body: ReviewBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Review a public chart's current revision, or replace the caller's note on it.

    Args:
        chart_id: Chart id.
        body: The review.
        context: App context.
        principal: The reviewer.

    Returns:
        Response: Empty response.
    """
    reviewer = principal.require_account()
    note = body.note.strip() if body.note and body.note.strip() else None
    check_text(context, {"review_note": note}, None)
    async with context.database.transaction() as connection:
        access = await load_reviewable(connection, principal, chart_id)
        if access.is_owner or await collaborators_db.get_collaborator(
            connection, chart_id, reviewer.sonolus_id
        ):
            raise forbidden("error.chart.own_review")
        saved = await reviews_db.save_review(connection, chart_id, reviewer.sonolus_id, note)
        reviews = await reviews_db.count_reviews(connection, chart_id, saved.revision)
        await staff_actions_db.log_action(
            connection,
            reviewer.sonolus_id,
            False,
            "review",
            "chart",
            chart_id,
            None,
            json.dumps({"revision": saved.revision, "note": note}),
        )
    context.discord.chart_review(
        present.discord_chart(access.chart, context.storage),
        staff_log.actor_label(principal),
        "added" if saved.added else "updated",
        note,
        saved.revision,
        reviews,
    )
    return Response(status_code=204)


@router.delete("/{chart_id}/review", status_code=204)
async def unreview_chart(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Remove the caller's review of a chart's current revision.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The reviewer.

    Returns:
        Response: Empty response.
    """
    reviewer = principal.require_account()
    principal.require_permission("chart.review")
    async with context.database.transaction() as connection:
        access = await load_chart(connection, principal, chart_id)
        revision = await reviews_db.delete_review(connection, chart_id, reviewer.sonolus_id)
        if revision is None:
            raise not_found("error.review.not_found")
        reviews = await reviews_db.count_reviews(connection, chart_id, revision)
        await staff_actions_db.log_action(
            connection,
            reviewer.sonolus_id,
            False,
            "unreview",
            "chart",
            chart_id,
            None,
            json.dumps({"revision": revision}),
        )
    context.discord.chart_review(
        present.discord_chart(access.chart, context.storage),
        staff_log.actor_label(principal),
        "removed",
        None,
        revision,
        reviews,
    )
    return Response(status_code=204)


@router.post("/{chart_id}/needs-review", status_code=204)
async def mark_needs_review(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Send a reviewed public chart back to the review queue with a revision that only asks for it.

    A revision nobody has reviewed yet is in the queue already, so that one is refused.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The staff member, or the admin key.

    Returns:
        Response: Empty response.
    """
    async with context.database.transaction() as connection:
        access = await load_reviewable(connection, principal, chart_id)
        if access.is_owner or (
            principal.sonolus_id is not None
            and await collaborators_db.get_collaborator(connection, chart_id, principal.sonolus_id)
        ):
            raise forbidden("error.chart.own_review")
        revision = await reviews_db.lock_current_revision(connection, chart_id)
        if revision is None:
            raise not_found("error.chart.not_found")
        if not await reviews_db.count_reviews(connection, chart_id, revision):
            raise conflict("error.chart.review_pending")
        await reviews_db.request_review(
            connection, chart_id, principal.sonolus_id, principal.is_admin_key
        )
    return Response(status_code=204)


@router.get("/{chart_id}/revisions", response_model=list[schemas.ChartRevision])
async def chart_revisions(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
) -> list[schemas.ChartRevision]:
    """List a chart's revisions, newest first, each with what changed, its reviews and visibility changes.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.ChartRevision]: The revisions.
    """
    principal.require_permission("chart.review")
    async with context.database.connection() as connection:
        await load_chart(connection, principal, chart_id)
        revisions = await reviews_db.list_revisions(connection, chart_id)
        reviews = await reviews_db.list_reviews(connection, chart_id)
        changes = await visibility_changes_db.list_changes(connection, chart_id)
    return present.chart_revisions(revisions, reviews, changes)


@router.get("/{chart_id}/related", response_model=list[schemas.Chart])
async def related_charts(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> list[schemas.Chart]:
    """List public charts related to a chart: played and liked by the same people, or alike.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.Chart]: The charts, best first.
    """
    viewer_id = principal.sonolus_id
    async with context.database.connection() as connection:
        access = await load_chart(connection, principal, chart_id)
        rows = await recommendations.related(
            connection,
            context.constants.recommendations,
            access.chart,
            viewer_id,
            await social_db.blocked_ids(connection, viewer_id),
        )
    return [present.chart(row, context.storage) for row in rows]


@router.post("/{chart_id}/transfer", response_model=schemas.OwnershipOffer)
async def offer_chart(
    chart_id: str,
    body: TransferBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> schemas.OwnershipOffer:
    """Offer a chart to one of its collaborators, replacing the chart's earlier offer.

    The chart changes hands once they accept; the owner then stays on as a full collaborator.

    Args:
        chart_id: Chart id.
        body: Who to offer it to.
        context: App context.
        principal: The caller.

    Returns:
        schemas.OwnershipOffer: The offer.
    """
    account = principal.require_account()
    expiry = context.constants.charts.invite_expiry_days
    async with context.database.transaction() as connection:
        await social_db.lock_accounts(connection, [account.sonolus_id, body.account_id])
        await collaborators_db.lock_chart_members(connection, chart_id)
        access = await load_chart(connection, principal, chart_id)
        if not access.is_owner:
            raise forbidden("error.ownership.not_owner")
        if access.chart.deleted_at is not None:
            raise not_found("error.chart.not_found")
        if await collaborators_db.get_collaborator(connection, chart_id, body.account_id) is None:
            raise bad_request("error.ownership.not_collaborator")
        target = await accounts_db.get_account(connection, body.account_id)
        if target is None or target.deleted_at is not None:
            raise not_found("error.account.not_found")
        if target.banned:
            raise conflict("error.collaboration.account_banned")
        if await social_db.blocked_either_way(connection, account.sonolus_id, body.account_id):
            raise forbidden("error.ownership.blocked")
        previous = await ownership_db.get_offer(connection, chart_id, expiry)
        offer = await ownership_db.create_offer(
            connection, chart_id, account.sonolus_id, body.account_id, expiry
        )
        if previous is None or previous.to_id != body.account_id:
            await notify.send(
                connection,
                account.sonolus_id,
                body.account_id,
                "ownership_offer",
                {
                    "chart": access.chart.title,
                    "chart_id": chart_id,
                    "owner": notify.account_label(account),
                    "owner_id": account.sonolus_id,
                    "expires_at": offer.expires_at.isoformat(),
                },
            )
    return present.ownership_offer(offer, context.storage)


@router.get("/{chart_id}/transfer", response_model=schemas.OwnershipOffer)
async def get_chart_offer(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="chart:read"))],
) -> schemas.OwnershipOffer:
    """Return a chart's pending ownership offer, to its owner or the collaborator offered it.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        schemas.OwnershipOffer: The offer.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        await load_chart(connection, principal, chart_id)
        offer = await ownership_db.get_offer(
            connection, chart_id, context.constants.charts.invite_expiry_days
        )
    if offer is None or account.sonolus_id not in (offer.from_id, offer.to_id):
        raise not_found("error.ownership.offer_not_found")
    return present.ownership_offer(offer, context.storage)


@router.delete("/{chart_id}/transfer", status_code=204)
async def cancel_chart_offer(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> Response:
    """Withdraw a chart's ownership offer.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    async with context.database.connection() as connection:
        access = await load_chart(connection, principal, chart_id)
        if not access.is_owner:
            raise forbidden("error.ownership.not_owner")
        if not await ownership_db.cancel_offer(connection, chart_id, access.chart.author):
            raise not_found("error.ownership.offer_not_found")
    return Response(status_code=204)
