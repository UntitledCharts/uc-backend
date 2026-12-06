import math
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Path, Query, Response, UploadFile
from pydantic import Field

from app.auth.catalog import SCOPE_DESCRIPTIONS
from app.auth.principal import Principal, auth
from app.context import AppContext, get_context
from app.database import account_settings as settings_db
from app.database import accounts as accounts_db
from app.database import charts as charts_db
from app.database import collaborators as collaborators_db
from app.database import connections as connections_db
from app.database import interests as interests_db
from app.database import leaderboards as leaderboards_db
from app.database import notifications as notifications_db
from app.database import oauth as oauth_db
from app.database import ownership as ownership_db
from app.database import permissions as permissions_db
from app.database import social as social_db
from app.errors import bad_request, conflict, not_found
from app.models import present, schemas
from app.notifications import OPTIONAL_TEMPLATES, NotificationKind, Severity
from app.services import account_tags, chart_files, interests, notify, providers, recommendations
from app.services.interests import Activity, ChartAction
from app.tags import official_tag_names
from app.services.uploads import read_limited
from app.settings import ProviderConfig

router = APIRouter(prefix="/v1/me", tags=["me"])

WEBSITE_ONLY = ("website",)


def _settings(settings: settings_db.AccountSettingsRow) -> schemas.AccountSettings:
    """Present settings with every template people may turn off, sent unless turned off.

    Args:
        settings: Stored settings.

    Returns:
        schemas.AccountSettings: The settings.
    """
    return schemas.AccountSettings(
        collaboration_invites=settings.collaboration_invites,
        notifications={
            template: settings.notifications.get(template, True)
            for template in sorted(OPTIONAL_TEMPLATES)
        },
        interest_tracking=settings.interest_tracking,
    )


class UpdateMe(schemas.Schema):
    """Profile fields to change.

    Attributes:
        description: New description, or None to clear it.
    """

    description: str | None = Field(default=None)


class SettingsChange(schemas.Schema):
    """Settings to change; only fields present are changed.

    Attributes:
        collaboration_invites: Whether others may invite the account to collaborate on charts.
        notifications: Notification template to whether it's sent; only templates people may
            turn off are accepted, and the whole map is replaced.
        interest_tracking: Whether interests are recorded and used, and skill is shown.
    """

    collaboration_invites: bool | None = None
    notifications: dict[str, bool] | None = None
    interest_tracking: bool | None = None


class ActivityEvent(schemas.Schema):
    """Something the caller did on the website.

    Attributes:
        type: preview (listened to the preview), dwell (stayed on a chart page), open_in_sonolus,
            download, or tag_click.
        chart_id: Chart, for every type but tag_click.
        tag: Official tag, for tag_click.
        seconds: How long, for preview and dwell.
    """

    type: Literal["preview", "dwell", "open_in_sonolus", "download", "tag_click"]
    chart_id: str | None = Field(default=None, max_length=64)
    tag: str | None = Field(default=None, max_length=100)
    seconds: float | None = Field(default=None, ge=0, le=86400)


class ActivityBatch(schemas.Schema):
    """Website activity collected since the last report.

    Attributes:
        events: The events, oldest first; only the first ones count.
    """

    events: list[ActivityEvent] = Field(min_length=1, max_length=200)


class ShownNotifications(schemas.Schema):
    """The notifications a list just showed.

    Attributes:
        ids: Their ids.
    """

    ids: list[Annotated[int, Field(ge=1, le=2147483647)]] = Field(min_length=1, max_length=100)


class ReadState(schemas.Schema):
    """New read state of a notification.

    Attributes:
        is_read: Whether the notification is read.
    """

    is_read: bool


def enabled_provider(context: AppContext, provider: providers.Provider) -> ProviderConfig:
    """Return an enabled provider's settings or fail.

    Args:
        context: App context.
        provider: Provider name.

    Returns:
        ProviderConfig: The settings.
    """
    config = getattr(context.config.connections, provider)
    if not config.enabled:
        raise not_found("error.connection.provider_disabled", provider=provider)
    return config


@router.get("", response_model=schemas.Me)
async def get_me(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:read"))],
) -> schemas.Me:
    """Return the caller's account.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        schemas.Me: The account.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        unread, critical = await notifications_db.unread_counts(connection, account.sonolus_id)
        permissions = await permissions_db.get_permissions(connection, account.sonolus_id)
        badges = await account_tags.load_badges(
            connection, account.sonolus_id, permissions, context.storage
        )
    return schemas.Me(
        account=present.public_account(account, permissions, badges, context.storage),
        unread_notifications=unread,
        unread_critical_notifications=critical,
        upload_cooldown_until=account.chart_upload_cooldown,
    )


@router.patch("", status_code=204)
async def update_me(
    body: UpdateMe,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:edit", banned=False))],
) -> Response:
    """Change the caller's profile description.

    Args:
        body: Fields to change.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    if "description" in body.model_fields_set:
        limit = context.constants.text.max_lengths["account_description"]
        if body.description is not None and len(body.description) > limit:
            raise bad_request("error.text.too_long", field="description", limit=limit)
        async with context.database.connection() as connection:
            await accounts_db.update_description(connection, account.sonolus_id, body.description)
    return Response(status_code=204)


@router.get("/settings", response_model=schemas.AccountSettings)
async def get_settings(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:read"))],
) -> schemas.AccountSettings:
    """Return the caller's settings.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        schemas.AccountSettings: The settings.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        settings = await settings_db.get_settings(connection, account.sonolus_id)
    return _settings(settings)


@router.patch("/settings", response_model=schemas.AccountSettings)
async def update_settings(
    body: SettingsChange,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:edit", banned=False))],
) -> schemas.AccountSettings:
    """Change some of the caller's settings.

    Args:
        body: Settings to change.
        context: App context.
        principal: The caller.

    Returns:
        schemas.AccountSettings: The settings after the change.
    """
    account = principal.require_account()
    if body.notifications is not None and not set(body.notifications) <= OPTIONAL_TEMPLATES:
        raise bad_request("error.settings.unknown_notification")
    changes = {
        field: getattr(body, field)
        for field in body.model_fields_set
        if getattr(body, field) is not None
    }
    async with context.database.connection() as connection:
        if changes:
            settings = await settings_db.update_settings(connection, account.sonolus_id, changes)
        else:
            settings = await settings_db.get_settings(connection, account.sonolus_id)
    return _settings(settings)


async def _replace_image(
    context: AppContext, principal: Principal, upload: UploadFile, kind: str
) -> schemas.ImageRef:
    """Replace the caller's avatar or banner.

    Args:
        context: App context.
        principal: The caller.
        upload: Uploaded image.
        kind: ``profile`` or ``banner``.

    Returns:
        schemas.ImageRef: The new image.
    """
    account = principal.require_account()
    limit_key = "avatar" if kind == "profile" else "banner"
    data = await read_limited(upload, context.constants.files.max_sizes[limit_key], "file")
    images = context.constants.images
    size = images.avatar_size if kind == "profile" else images.banner_size
    processed = await context.run_blocking(
        chart_files.process_profile_image, data, size, images.max_pixels
    )
    prefix = f"{account.sonolus_id}/{kind}/"
    old_keys = [
        key
        for key in await context.storage.list_keys(prefix)
        if not key.startswith(prefix + processed.file_hash)
    ]
    await context.storage.put_many(
        [
            (prefix + processed.file_hash, processed.png, "image/png"),
            (prefix + processed.file_hash + "_webp", processed.webp, "image/webp"),
        ]
    )
    async with context.database.connection() as connection:
        if kind == "profile":
            await accounts_db.update_profile_hash(
                connection, account.sonolus_id, processed.file_hash
            )
        else:
            await accounts_db.update_banner_hash(
                connection, account.sonolus_id, processed.file_hash
            )
    await context.storage.discard_keys(old_keys)
    key = prefix + processed.file_hash
    return schemas.ImageRef(
        hash=processed.file_hash,
        url=context.storage.public_url(key),
        webp_url=context.storage.public_url(key + "_webp"),
    )


async def _remove_image(context: AppContext, principal: Principal, kind: str) -> None:
    """Remove the caller's avatar or banner.

    Args:
        context: App context.
        principal: The caller.
        kind: ``profile`` or ``banner``.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        if kind == "profile":
            await accounts_db.update_profile_hash(connection, account.sonolus_id, None)
        else:
            await accounts_db.update_banner_hash(connection, account.sonolus_id, None)
    await context.storage.discard_prefix(f"{account.sonolus_id}/{kind}/")


@router.put("/avatar", response_model=schemas.ImageRef)
async def put_avatar(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:edit", banned=False))],
    file: Annotated[UploadFile, File()],
) -> schemas.ImageRef:
    """Replace the caller's avatar.

    Args:
        context: App context.
        principal: The caller.
        file: Uploaded image.

    Returns:
        schemas.ImageRef: The new avatar.
    """
    return await _replace_image(context, principal, file, "profile")


@router.delete("/avatar", status_code=204)
async def delete_avatar(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:edit", banned=False))],
) -> Response:
    """Remove the caller's avatar.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    await _remove_image(context, principal, "profile")
    return Response(status_code=204)


@router.put("/banner", response_model=schemas.ImageRef)
async def put_banner(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:edit", banned=False))],
    file: Annotated[UploadFile, File()],
) -> schemas.ImageRef:
    """Replace the caller's banner.

    Args:
        context: App context.
        principal: The caller.
        file: Uploaded image.

    Returns:
        schemas.ImageRef: The new banner.
    """
    return await _replace_image(context, principal, file, "banner")


@router.delete("/banner", status_code=204)
async def delete_banner(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:edit", banned=False))],
) -> Response:
    """Remove the caller's banner.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    await _remove_image(context, principal, "banner")
    return Response(status_code=204)


@router.get("/notifications", response_model=schemas.NotificationPage)
async def list_notifications(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="notifications:read"))],
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
    only_unread: bool = False,
    offset: Annotated[int | None, Query(ge=0, le=100000000)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    kind: NotificationKind | None = None,
    severity: Severity | None = None,
) -> schemas.NotificationPage:
    """List the caller's notifications, newest first.

    Args:
        context: App context.
        principal: The caller.
        page: Zero-based page, used when offset is absent.
        only_unread: Only unread notifications.
        offset: Notifications to skip; replaces page.
        limit: Notifications returned, and the page size of page and page_count.
        kind: Only this kind: charts, comments (and replays), account, or staff for custom ones.
        severity: Only this severity.

    Returns:
        schemas.NotificationPage: The page.
    """
    account = principal.require_account()
    page_size = limit if limit is not None else context.constants.notifications.page_size
    skip = offset if offset is not None else page * page_size
    async with (
        context.database.connection() as connection,
        connection.transaction(isolation="repeatable_read", readonly=True),
    ):
        rows, total = await notifications_db.list_notifications(
            connection, account.sonolus_id, skip, page_size, only_unread, kind, severity
        )
        unread, critical = await notifications_db.unread_counts(connection, account.sonolus_id)
    return schemas.NotificationPage(
        items=[present.notification(row) for row in rows],
        page=skip // page_size,
        page_count=present.page_count(total, page_size),
        total=total,
        unread_count=unread,
        unread_critical=critical,
    )


@router.post("/notifications/read", status_code=204)
async def mark_notifications_read(
    body: ShownNotifications,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="notifications:write"))],
) -> Response:
    """Mark the notifications a list just showed read, and only those.

    Args:
        body: The shown notifications; ids of other accounts' ones are ignored.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        await notifications_db.mark_read(connection, account.sonolus_id, body.ids)
    return Response(status_code=204)


@router.get("/notifications/{notification_id}", response_model=schemas.Notification)
async def read_notification(
    notification_id: Annotated[int, Path(ge=1, le=2147483647)],
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="notifications:read"))],
) -> schemas.Notification:
    """Open a notification, marking it read when the caller may change notifications.

    Args:
        notification_id: Notification id.
        context: App context.
        principal: The caller.

    Returns:
        schemas.Notification: The notification.
    """
    account = principal.require_account()
    fetch = (
        notifications_db.read_notification
        if principal.has_scope("notifications:write")
        else notifications_db.get_notification
    )
    async with context.database.connection() as connection:
        row = await fetch(connection, notification_id, account.sonolus_id)
    if row is None:
        raise not_found("error.notification.not_found")
    return present.notification(row)


@router.patch("/notifications/{notification_id}", response_model=schemas.Notification)
async def set_notification_read(
    notification_id: Annotated[int, Path(ge=1, le=2147483647)],
    body: ReadState,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="notifications:write"))],
) -> schemas.Notification:
    """Mark a notification read or unread and return it, so OAuth apps also need notifications:read.

    Args:
        notification_id: Notification id.
        body: New read state.
        context: App context.
        principal: The caller.

    Returns:
        schemas.Notification: The notification.
    """
    account = principal.require_account()
    principal.require_scope("notifications:read")
    async with context.database.connection() as connection:
        row = await notifications_db.set_read(
            connection, notification_id, account.sonolus_id, body.is_read
        )
    if row is None:
        raise not_found("error.notification.not_found")
    return present.notification(row)


@router.delete("/notifications/{notification_id}", status_code=204)
async def delete_notification(
    notification_id: Annotated[int, Path(ge=1, le=2147483647)],
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="notifications:write"))],
) -> Response:
    """Delete one of the caller's notifications.

    Args:
        notification_id: Notification id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        if not await notifications_db.delete_notification(
            connection, notification_id, account.sonolus_id
        ):
            raise not_found("error.notification.not_found")
    return Response(status_code=204)


@router.get("/connections", response_model=list[schemas.ConnectionInfo])
async def list_connections(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, oauth=False, session_types=WEBSITE_ONLY))
    ],
) -> list[schemas.ConnectionInfo]:
    """List the caller's linked sign-in providers.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.ConnectionInfo]: The links.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        rows = await connections_db.list_connections(connection, account.sonolus_id)
    return [
        schemas.ConnectionInfo(
            provider=row.provider,
            provider_user_id=row.provider_user_id,
            display_name=row.provider_display_name,
            linked_at=row.linked_at,
        )
        for row in rows
    ]


@router.post("/connections/{provider}/start", response_model=schemas.AuthorizationStart)
async def start_link(
    provider: providers.Provider,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, oauth=False, session_types=WEBSITE_ONLY))
    ],
) -> schemas.AuthorizationStart:
    """Start linking a Discord or Google account.

    Args:
        provider: Provider name.
        context: App context.
        principal: The caller.

    Returns:
        schemas.AuthorizationStart: Where to send the user.
    """
    account = principal.require_account()
    config = enabled_provider(context, provider)
    secret = context.config.keys.token_secret
    state = providers.encode_state(
        secret,
        provider,
        "link",
        account.sonolus_id,
        context.constants.connections.state_seconds,
    )
    return schemas.AuthorizationStart(
        url=providers.authorize_url(config, provider, state, secret, providers.state_nonce(state))
    )


@router.post("/connections/{provider}", response_model=schemas.ConnectionInfo)
async def finish_link(
    provider: providers.Provider,
    body: schemas.ProviderCallback,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, oauth=False, session_types=WEBSITE_ONLY))
    ],
) -> schemas.ConnectionInfo:
    """Finish linking a Discord or Google account.

    Args:
        provider: Provider name.
        body: Code and state from the provider redirect.
        context: App context.
        principal: The caller.

    Returns:
        schemas.ConnectionInfo: The new link.
    """
    account = principal.require_account()
    config = enabled_provider(context, provider)
    secret = context.config.keys.token_secret
    state = providers.decode_state(secret, body.state, provider, "link")
    if state.sonolus_id != account.sonolus_id:
        raise bad_request("error.connection.invalid_state")
    identity = await providers.exchange_code(
        context.http,
        config,
        provider,
        body.code,
        providers.code_verifier(secret, state.nonce),
    )
    async with context.database.transaction() as connection:
        existing = await connections_db.find_by_provider_user(
            connection, provider, identity.user_id
        )
        if existing is not None and existing.sonolus_id != account.sonolus_id:
            raise conflict("error.connection.already_linked", provider=provider)
        encrypted_access = encrypted_refresh = None
        if config.store_tokens:
            encrypted_access = context.cipher.encrypt(identity.access_token, account.sonolus_id)
            if identity.refresh_token:
                encrypted_refresh = context.cipher.encrypt(
                    identity.refresh_token, account.sonolus_id
                )
        await connections_db.save_connection(
            connection,
            account.sonolus_id,
            provider,
            identity.user_id,
            identity.display_name,
            encrypted_access,
            encrypted_refresh,
            identity.expires_at if config.store_tokens else None,
        )
        saved = await connections_db.get_connection(connection, account.sonolus_id, provider)
    assert saved is not None
    return schemas.ConnectionInfo(
        provider=saved.provider,
        provider_user_id=saved.provider_user_id,
        display_name=saved.provider_display_name,
        linked_at=saved.linked_at,
    )


@router.delete("/connections/{provider}", status_code=204)
async def unlink(
    provider: providers.Provider,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, oauth=False, session_types=WEBSITE_ONLY))
    ],
) -> Response:
    """Unlink a Discord or Google account.

    Args:
        provider: Provider name.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        if not await connections_db.delete_connection(connection, account.sonolus_id, provider):
            raise not_found("error.connection.not_linked", provider=provider)
    return Response(status_code=204)


@router.get("/oauth-authorizations", response_model=list[schemas.OAuthAuthorization])
async def list_authorizations(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, oauth=False, session_types=WEBSITE_ONLY))
    ],
) -> list[schemas.OAuthAuthorization]:
    """List the third-party apps the caller authorized.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.OAuthAuthorization]: One entry per app.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        rows = await oauth_db.list_authorizations(connection, account.sonolus_id)
    return [
        schemas.OAuthAuthorization(
            client_id=row.client_id,
            name=row.name,
            description=row.description,
            scopes=[
                schemas.ScopeInfo(scope=scope, description=SCOPE_DESCRIPTIONS.get(scope, scope))
                for scope in sorted(row.scopes)
            ],
            authorized_at=row.authorized_at,
            last_used_at=row.last_used_at,
        )
        for row in rows
    ]


@router.delete("/oauth-authorizations/{client_id}", status_code=204)
async def revoke_authorization(
    client_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, oauth=False, session_types=WEBSITE_ONLY))
    ],
) -> Response:
    """Revoke a third-party app's access.

    Args:
        client_id: App client id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.transaction() as connection:
        if not await oauth_db.revoke_authorization(connection, account.sonolus_id, client_id):
            raise not_found("error.oauth.not_authorized")
    return Response(status_code=204)


@router.get("/collaboration-invites", response_model=list[schemas.CollaboratorInvite])
async def list_invites(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="notifications:read"))],
) -> list[schemas.CollaboratorInvite]:
    """List collaboration invites the caller received.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.CollaboratorInvite]: The invites.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        rows = await collaborators_db.list_invites_for_account(
            connection, account.sonolus_id, context.constants.charts.invite_expiry_days
        )
    return [present.collaborator_invite(row, context.storage) for row in rows]


@router.post("/collaboration-invites/{invite_id}/accept", status_code=204)
async def accept_invite(
    invite_id: UUID,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Accept a collaboration invite.

    Args:
        invite_id: Invite id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.transaction() as connection:
        chart_id = await collaborators_db.invite_chart(connection, invite_id)
        if chart_id is None:
            raise not_found("error.collaboration.invite_not_found")
        await collaborators_db.lock_chart_members(connection, chart_id)
        invite = await collaborators_db.take_invite(
            connection, invite_id, account.sonolus_id, context.constants.charts.invite_expiry_days
        )
        if invite is None:
            raise not_found("error.collaboration.invite_not_found")
        valid = await collaborators_db.invite_still_valid(connection, invite)
        if valid:
            await collaborators_db.add_collaborator(
                connection,
                invite.chart_id,
                account.sonolus_id,
                invite.permissions,
                invite.invited_by,
            )
            await notify.send(
                connection,
                account.sonolus_id,
                invite.invited_by,
                "collaboration_accepted",
                {
                    "chart": invite.chart_title,
                    "chart_id": invite.chart_id,
                    "collaborator": notify.account_label(account),
                    "collaborator_id": account.sonolus_id,
                },
            )
    if not valid:
        raise not_found("error.collaboration.invite_not_found")
    return Response(status_code=204)


@router.post("/collaboration-invites/{invite_id}/decline", status_code=204)
async def decline_invite(
    invite_id: UUID,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> Response:
    """Decline a collaboration invite.

    Args:
        invite_id: Invite id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        invite = await collaborators_db.take_invite(
            connection, invite_id, account.sonolus_id, context.constants.charts.invite_expiry_days
        )
        if invite is None:
            raise not_found("error.collaboration.invite_not_found")
    return Response(status_code=204)


@router.get("/ownership-offers", response_model=list[schemas.OwnershipOffer])
async def list_ownership_offers(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="notifications:read"))],
) -> list[schemas.OwnershipOffer]:
    """List the charts offered to the caller.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.OwnershipOffer]: The offers, newest first.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        rows = await ownership_db.list_offers_for_account(
            connection, account.sonolus_id, context.constants.charts.invite_expiry_days
        )
    return [present.ownership_offer(row, context.storage) for row in rows]


@router.post("/ownership-offers/{chart_id}/accept", status_code=204)
async def accept_ownership_offer(
    chart_id: Annotated[str, Path(max_length=64)],
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Take over a chart offered to the caller; its old owner stays on as a full collaborator.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    expiry = context.constants.charts.invite_expiry_days
    async with context.database.transaction() as connection:
        pending = await ownership_db.get_offer(connection, chart_id, expiry)
        if pending is None or pending.to_id != account.sonolus_id:
            raise not_found("error.ownership.offer_not_found")
        await social_db.lock_accounts(connection, [pending.from_id, account.sonolus_id])
        await collaborators_db.lock_chart_members(connection, chart_id)
        offer = await ownership_db.take_offer(connection, chart_id, account.sonolus_id, expiry)
        if (
            offer is None
            or offer.from_id != pending.from_id
            or not await ownership_db.transfer(
                connection, chart_id, offer.from_id, account.sonolus_id
            )
        ):
            raise not_found("error.ownership.offer_not_found")
        await notify.send(
            connection,
            account.sonolus_id,
            offer.from_id,
            "ownership_accepted",
            {
                "chart": offer.chart_title,
                "chart_id": chart_id,
                "owner": notify.account_label(account),
                "owner_id": account.sonolus_id,
            },
        )
    return Response(status_code=204)


@router.post("/ownership-offers/{chart_id}/decline", status_code=204)
async def decline_ownership_offer(
    chart_id: Annotated[str, Path(max_length=64)],
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> Response:
    """Turn down a chart offered to the caller.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        offer = await ownership_db.take_offer(
            connection, chart_id, account.sonolus_id, context.constants.charts.invite_expiry_days
        )
    if offer is None:
        raise not_found("error.ownership.offer_not_found")
    return Response(status_code=204)


@router.get("/blocks", response_model=schemas.Page[schemas.FollowEntry])
async def list_blocks(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
) -> schemas.Page[schemas.FollowEntry]:
    """List the accounts the caller blocked, newest first.

    Args:
        context: App context.
        principal: The caller.
        page: Zero-based page.

    Returns:
        schemas.Page[schemas.FollowEntry]: The page.
    """
    account = principal.require_account()
    page_size = context.constants.social.page_size
    async with context.database.connection() as connection:
        rows, total = await social_db.list_blocks(connection, account.sonolus_id, page, page_size)
        ids = [row.blocked_id for row in rows]
        accounts = await accounts_db.get_accounts(connection, ids)
        tags = await account_tags.load(connection, ids, context.storage)
    return schemas.Page[schemas.FollowEntry](
        items=[
            schemas.FollowEntry(
                account=present.tagged_account(accounts[row.blocked_id], tags, context.storage),
                created_at=row.created_at,
            )
            for row in rows
            if row.blocked_id in accounts
        ],
        page=page,
        page_count=present.page_count(total, page_size),
    )


@router.get("/follow-suggestions", response_model=list[schemas.TaggedAccount])
async def follow_suggestions(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, scope="user:read"))],
) -> list[schemas.TaggedAccount]:
    """Suggest charters to follow, from who the caller follows and whose charts they engage with.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.TaggedAccount]: Suggested accounts, best first.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        profile = await interests.load_profile(
            connection, account.sonolus_id, context.constants.interests
        )
        rows = await recommendations.follow_suggestions(
            connection, context.constants.recommendations, account.sonolus_id, profile
        )
        tags = await account_tags.load(
            connection, [row.sonolus_id for row in rows], context.storage
        )
    return [present.tagged_account(row, tags, context.storage) for row in rows]


@router.get("/interests", response_model=schemas.Interests)
async def get_interests(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> schemas.Interests:
    """Show what the site has learned about the caller's taste.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        schemas.Interests: The interests, strongest first.
    """
    account = principal.require_account()
    constants = context.constants.interests
    async with context.database.connection() as connection:
        settings = await settings_db.get_settings(connection, account.sonolus_id)
        paused = bool(await permissions_db.get_permissions(connection, account.sonolus_id))
        state, rows = await interests_db.get_profile(connection, account.sonolus_id)
        profile = interests.profile_from_rows(state, rows, constants.half_life_actions)
        prefs = interests.preferences(profile, await recommendations.site_shares(connection))
        charters = sorted(prefs.charters.items(), key=lambda item: -item[1])[: constants.shown]
        charter_accounts = await accounts_db.get_accounts(connection, [key for key, _ in charters])

    def top_shares(values: dict[str, float]) -> list[schemas.InterestShare]:
        ranked = sorted(values.items(), key=lambda item: (-item[1], item[0]))[: constants.shown]
        return [schemas.InterestShare(key=key, share=round(share, 4)) for key, share in ranked]

    def top_lifts(values: dict[str, float]) -> list[schemas.InterestLift]:
        ranked = sorted(values.items(), key=lambda item: (-abs(item[1]), item[0]))[
            : constants.shown
        ]
        return [
            schemas.InterestLift(key=key, lift=round(math.exp(lift), 3)) for key, lift in ranked
        ]

    return schemas.Interests(
        tracking=settings.interest_tracking,
        paused=paused,
        levels=top_shares({str(level): share for level, share in prefs.levels.items()}),
        difficulties=top_shares(prefs.difficulties),
        tags=top_lifts(prefs.tags),
        tiers=top_lifts({str(tier): lift for tier, lift in prefs.tiers.items()}),
        charters=[
            schemas.CharterInterest(
                account=present.account_summary(charter_accounts[key]), share=round(share, 4)
            )
            for key, share in charters
            if key in charter_accounts and charter_accounts[key].deleted_at is None
        ],
    )


@router.delete("/interests", status_code=204)
async def wipe_interests(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> Response:
    """Delete everything recorded about the caller's interests.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.transaction() as connection:
        await interests_db.wipe(connection, account.sonolus_id)
    return Response(status_code=204)


@router.post("/interests/merge", status_code=204)
async def merge_history(
    body: schemas.History,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, oauth=False, session_types=WEBSITE_ONLY))
    ],
) -> Response:
    """Add what the browser looked at while logged out to the caller's interests, once at login.

    Args:
        body: The browser's history.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    constants = context.constants.interests
    async with context.database.transaction() as connection:
        if not await interests_db.tracking_allowed(connection, account.sonolus_id, True):
            return Response(status_code=204)
        for activity in await interests.history_activities(
            connection, constants, context.constants.rating, body
        ):
            await interests.record(connection, account.sonolus_id, activity, constants)
    return Response(status_code=204)


@router.post("/activity", status_code=204)
async def report_activity(
    body: ActivityBatch,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[
        Principal, Depends(auth(account=True, oauth=False, session_types=WEBSITE_ONLY))
    ],
) -> Response:
    """Record website activity in the caller's interests.

    Previews and page visits only count past a minimum time, and each chart or tag counts once
    per report.

    Args:
        body: The activity.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    constants = context.constants.interests
    minimums = {"preview": constants.preview_min_seconds, "dwell": constants.dwell_min_seconds}
    seen: set[tuple[str, str]] = set()
    chart_events: list[tuple[ChartAction, str]] = []
    tags: list[str] = []
    official = official_tag_names()
    for event in body.events[: constants.max_activity_events]:
        if event.type == "tag_click":
            if event.tag in official and ("tag_click", event.tag) not in seen:
                seen.add(("tag_click", event.tag))
                tags.append(event.tag)
            continue
        if event.chart_id is None or (event.type, event.chart_id) in seen:
            continue
        if event.type in minimums and (event.seconds or 0) < minimums[event.type]:
            continue
        seen.add((event.type, event.chart_id))
        chart_events.append((event.type, event.chart_id))
    async with context.database.transaction() as connection:
        if not await interests_db.tracking_allowed(connection, account.sonolus_id, True):
            return Response(status_code=204)
        charts = await charts_db.get_charts(connection, [chart_id for _, chart_id in chart_events])
        for action, chart_id in chart_events:
            chart = charts.get(chart_id)
            if chart is None or chart.hidden or chart.status == "PRIVATE":
                continue
            await interests.record_chart(connection, account.sonolus_id, chart, action, constants)
        for tag in tags:
            activity = Activity(clock=constants.weights.tag_click)
            activity.add("tag", tag, constants.weights.tag_click)
            await interests.record(connection, account.sonolus_id, activity, constants)
    return Response(status_code=204)


@router.get("/skill", response_model=schemas.Skill)
async def get_skill(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> schemas.Skill:
    """Estimate the caller's skill from their best result on each chart, unless tracking is off.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        schemas.Skill: The estimate.
    """
    account = principal.require_account()
    constants = context.constants.interests
    async with context.database.connection() as connection:
        if not await interests_db.tracking_allowed(connection, account.sonolus_id, False):
            return schemas.Skill(levels=[])
        rows = await leaderboards_db.list_skill_levels(
            connection, account.sonolus_id, constants.skill_min_speed
        )
        speed = await leaderboards_db.typical_speed(connection, account.sonolus_id)
    estimated: int | None = None
    cleared = 0
    for row in reversed(rows):
        cleared += row.cleared
        if cleared >= constants.skill_min_clears:
            estimated = row.level
            break
    return schemas.Skill(
        estimated_level=estimated,
        typical_speed=None if speed is None else round(speed, 3),
        levels=[
            schemas.SkillLevel(
                level=row.level,
                charts=row.charts,
                cleared=row.cleared,
                full_combos=row.full_combos,
                all_perfects=row.all_perfects,
            )
            for row in rows
        ],
    )
