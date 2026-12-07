from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response
from pydantic import Field

from app.auth.catalog import (
    ALL_STAFF_PERMISSIONS,
    PERMISSION_INCLUDES,
    ROLE_PERMISSIONS,
    StaffPermission,
    effective_permissions,
    included_by,
    permission_description_key,
)
from app.badges import BADGES
from app.notifications import Severity
from app.auth.principal import Principal, auth
from app.context import AppContext, get_context
from app.database import accounts as accounts_db
from app.database import badges as badges_db
from app.database import charts as charts_db
from app.database import comments as comments_db
from app.database import notifications as notifications_db
from app.database import oauth as oauth_db
from app.database import permissions as permissions_db
from app.database import sessions as sessions_db
from app.database import social as social_db
from app.database import staff_actions as staff_actions_db
from app.database.accounts import AccountRow
from app.database.charts import ChartFilters
from app.database.core import Connection
from app.database.social import FollowRow
from app.errors import bad_request, conflict, forbidden, not_found
from app.models import present, schemas
from app.services import account_collaborations, account_tags, notify, purge, staff_log
from app.services.chart_access import check_chart_id, listable

router = APIRouter(prefix="/v1", tags=["accounts"])


class FollowBody(schemas.Schema):
    """How to follow an account.

    Attributes:
        notify: Whether to hear about its new charts.
    """

    notify: bool = True


class FollowBell(schemas.Schema):
    """A followed account's bell.

    Attributes:
        notify: Whether to hear about its new charts.
    """

    notify: bool


class BanRequest(schemas.Schema):
    """Ban options.

    Attributes:
        delete: Also schedule the account and its content for deletion, which needs the
            account.delete permission; False keeps a deletion that is already pending.
    """

    delete: bool = False


class BadgeGrant(schemas.Schema):
    """Badge level to grant.

    Attributes:
        level: Badge level, 1 by default.
    """

    level: int = 1


class SendNotification(schemas.Schema):
    """A notification to send.

    Attributes:
        account_id: Recipient account; ignored when chart_id is given.
        chart_id: Send to this chart's owner.
        title: Title.
        content: Body text.
        severity: How urgent it is, moderate unless staff pick another.
    """

    account_id: str | None = None
    chart_id: str | None = None
    title: str = Field(min_length=1)
    content: str | None = None
    severity: Severity = "moderate"


async def _target_account(connection: Connection, sonolus_id: str) -> AccountRow:
    """Load an account, or fail.

    Args:
        connection: Database connection.
        sonolus_id: Account id.

    Returns:
        AccountRow: The account.
    """
    account = await accounts_db.get_account(connection, sonolus_id)
    if account is None:
        raise not_found("error.account.not_found")
    return account


async def _check_staff_target(
    connection: Connection, principal: Principal, target: AccountRow
) -> None:
    """Reject acting on yourself or on someone the caller doesn't strictly outrank.

    Args:
        connection: Database connection.
        principal: The caller.
        target: Target account.
    """
    if principal.sonolus_id == target.sonolus_id:
        raise bad_request("error.staff.self_target")
    principal.require_outranks(
        await permissions_db.get_permissions(connection, target.sonolus_id), strict=True
    )


@router.get("/accounts/by-handle/{handle}", response_model=schemas.PublicAccount)
async def get_account_by_handle(
    handle: Annotated[int, Path(ge=0, le=2**63 - 1)],
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> schemas.PublicAccount:
    """Look up an account by Sonolus handle.

    Args:
        handle: Sonolus handle.
        context: App context.
        principal: The caller.

    Returns:
        schemas.PublicAccount: The account.
    """
    async with context.database.connection() as connection:
        account = await accounts_db.get_account_by_handle(connection, handle)
        if account is None:
            raise not_found("error.account.not_found")
        permissions = await permissions_db.get_permissions(connection, account.sonolus_id)
        badges = await account_tags.load_badges(
            connection, account.sonolus_id, permissions, context.storage
        )
    return present.public_account(account, permissions, badges, context.storage)


@router.get("/accounts/{account_id}", response_model=schemas.Profile)
async def get_profile(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> schemas.Profile:
    """Return a public profile with its most liked owned and credited charts.

    Args:
        account_id: Account id.
        context: App context.
        principal: The caller.

    Returns:
        schemas.Profile: The profile.
    """
    async with context.database.connection() as connection:
        account = await accounts_db.get_account(connection, account_id)
        if account is None:
            raise not_found("error.account.not_found")
        permissions = await permissions_db.get_permissions(connection, account_id)
        badges = await account_tags.load_badges(
            connection, account_id, permissions, context.storage
        )
        rows, _ = await charts_db.list_charts(
            connection,
            ChartFilters(owned_by=account_id, sort_by="likes"),
            0,
            context.constants.charts.profile_top_charts,
        )
        credited, _ = await charts_db.list_charts(
            connection,
            ChartFilters(credited_account=account_id, sort_by="likes"),
            0,
            context.constants.charts.profile_top_charts,
        )
        viewer: schemas.ProfileViewer | None = None
        viewer_id = principal.sonolus_id
        if viewer_id is not None and viewer_id != account_id:
            follow = await social_db.get_follow(connection, viewer_id, account_id)
            viewer = schemas.ProfileViewer(
                following=follow is not None,
                notify=follow is not None and follow.notify,
                blocked=await social_db.is_blocked(connection, viewer_id, account_id),
            )
    return schemas.Profile(
        account=present.public_account(account, permissions, badges, context.storage),
        charts=[present.chart(row, context.storage) for row in rows],
        collaborations=[present.chart(row, context.storage) for row in credited],
        viewer=viewer,
    )


async def _social_target(connection: Connection, account_id: str) -> AccountRow:
    """Load an account someone follows or blocks.

    Args:
        connection: Database connection.
        account_id: Account id.

    Returns:
        AccountRow: The account.
    """
    account = await accounts_db.get_account(connection, account_id)
    if account is None or account.deleted_at is not None:
        raise not_found("error.account.not_found")
    return account


@router.put("/accounts/{account_id}/follow", response_model=schemas.FollowState)
async def follow_account(
    account_id: str,
    body: FollowBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> schemas.FollowState:
    """Follow an account, or turn its new chart notifications on or off.

    Args:
        account_id: Account to follow.
        body: Follow options.
        context: App context.
        principal: The caller.

    Returns:
        schemas.FollowState: The follow.
    """
    account = principal.require_account()
    if account_id == account.sonolus_id:
        raise bad_request("error.follow.self")
    async with context.database.transaction() as connection:
        await social_db.lock_accounts(connection, [account.sonolus_id, account_id])
        await _social_target(connection, account_id)
        if await social_db.blocked_either_way(connection, account.sonolus_id, account_id):
            raise forbidden("error.follow.blocked")
        existing = await social_db.get_follow(connection, account.sonolus_id, account_id)
        if existing is None and (
            await social_db.following_count(connection, account.sonolus_id)
            >= context.constants.social.max_following
        ):
            raise conflict("error.follow.limit", limit=context.constants.social.max_following)
        created = await social_db.follow(connection, account.sonolus_id, account_id, body.notify)
        if created and await social_db.claim_follow_notice(
            connection, account.sonolus_id, account_id
        ):
            await notify.new_follower(connection, account, account_id)
    return schemas.FollowState(following=True, notify=body.notify)


@router.patch("/accounts/{account_id}/follow", response_model=schemas.FollowState)
async def set_follow_bell(
    account_id: str,
    body: FollowBell,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> schemas.FollowState:
    """Turn new chart notifications of a followed account on or off, never following it.

    Args:
        account_id: Followed account.
        body: The bell.
        context: App context.
        principal: The caller.

    Returns:
        schemas.FollowState: The follow.
    """
    account = principal.require_account()
    async with context.database.transaction() as connection:
        await social_db.lock_accounts(connection, [account.sonolus_id, account_id])
        if not await social_db.set_follow_notify(
            connection, account.sonolus_id, account_id, body.notify
        ):
            raise not_found("error.follow.not_following")
    return schemas.FollowState(following=True, notify=body.notify)


@router.delete("/accounts/{account_id}/follow", status_code=204)
async def unfollow_account(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> Response:
    """Stop following an account.

    Args:
        account_id: Followed account.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.transaction() as connection:
        await social_db.lock_accounts(connection, [account.sonolus_id, account_id])
        await social_db.unfollow(connection, account.sonolus_id, account_id)
    return Response(status_code=204)


async def _follow_page(
    context: AppContext,
    connection: Connection,
    rows: list[FollowRow],
    total: int,
    page: int,
    other: str,
    show_notify: bool,
) -> schemas.Page[schemas.FollowEntry]:
    """Present a page of follows.

    Args:
        context: App context.
        connection: Database connection.
        rows: The follows.
        total: Follows in total.
        page: Zero-based page.
        other: Which side of each follow is listed, follower_id or followee_id.
        show_notify: Whether to include the bell, on the caller's own following list.

    Returns:
        schemas.Page[schemas.FollowEntry]: The page.
    """
    ids = [getattr(row, other) for row in rows]
    accounts = await accounts_db.get_accounts(connection, ids)
    tags = await account_tags.load(connection, ids, context.storage)
    return schemas.Page[schemas.FollowEntry](
        items=[
            schemas.FollowEntry(
                account=present.tagged_account(
                    accounts[getattr(row, other)], tags, context.storage
                ),
                created_at=row.created_at,
                notify=row.notify if show_notify else None,
            )
            for row in rows
            if getattr(row, other) in accounts
        ],
        page=page,
        page_count=present.page_count(total, context.constants.social.page_size),
    )


@router.get("/accounts/{account_id}/followers", response_model=schemas.Page[schemas.FollowEntry])
async def list_followers(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
) -> schemas.Page[schemas.FollowEntry]:
    """List an account's followers, newest first.

    Args:
        account_id: Account id.
        context: App context.
        principal: The caller.
        page: Zero-based page.

    Returns:
        schemas.Page[schemas.FollowEntry]: The page.
    """
    page_size = context.constants.social.page_size
    async with context.database.connection() as connection:
        await _target_account(connection, account_id)
        rows, total = await social_db.list_followers(connection, account_id, page, page_size)
        return await _follow_page(context, connection, rows, total, page, "follower_id", False)


@router.get("/accounts/{account_id}/following", response_model=schemas.Page[schemas.FollowEntry])
async def list_following(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
) -> schemas.Page[schemas.FollowEntry]:
    """List the accounts an account follows, newest first.

    Args:
        account_id: Account id.
        context: App context.
        principal: The caller.
        page: Zero-based page.

    Returns:
        schemas.Page[schemas.FollowEntry]: The page, with bells on the caller's own list.
    """
    page_size = context.constants.social.page_size
    own = principal.sonolus_id == account_id and not principal.is_oauth
    async with context.database.connection() as connection:
        await _target_account(connection, account_id)
        rows, total = await social_db.list_following(connection, account_id, page, page_size)
        return await _follow_page(context, connection, rows, total, page, "followee_id", own)


@router.put("/accounts/{account_id}/block", status_code=204)
async def block_account(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> Response:
    """Block an account, ending follows, invites and ownership offers between the two.

    Args:
        account_id: Account to block.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    if account_id == account.sonolus_id:
        raise bad_request("error.block.self")
    async with context.database.transaction() as connection:
        await social_db.lock_accounts(connection, [account.sonolus_id, account_id])
        await _social_target(connection, account_id)
        if not await social_db.is_blocked(connection, account.sonolus_id, account_id) and (
            await social_db.block_count(connection, account.sonolus_id)
            >= context.constants.social.max_blocks
        ):
            raise conflict("error.block.limit", limit=context.constants.social.max_blocks)
        await social_db.block(connection, account.sonolus_id, account_id)
    return Response(status_code=204)


@router.delete("/accounts/{account_id}/block", status_code=204)
async def unblock_account(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False))],
) -> Response:
    """Remove a block.

    Args:
        account_id: Blocked account.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    account = principal.require_account()
    async with context.database.connection() as connection:
        await social_db.unblock(connection, account.sonolus_id, account_id)
    return Response(status_code=204)


@router.get("/accounts/{account_id}/stats", response_model=schemas.AccountStats)
async def get_stats(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth())],
) -> schemas.AccountStats:
    """Return an account's activity statistics.

    Args:
        account_id: Account id.
        context: App context.
        principal: The caller.

    Returns:
        schemas.AccountStats: The statistics.
    """
    async with context.database.connection() as connection:
        stats = await accounts_db.get_stats(connection, account_id)
    if stats is None:
        raise not_found("error.account.not_found")
    return schemas.AccountStats(
        liked_charts=stats.liked_charts_count,
        comments=stats.comments_count,
        charts_published=stats.charts_published,
        likes_received=stats.likes_received,
        comments_received=stats.comments_received,
    )


@router.get("/accounts/{account_id}/comments", response_model=schemas.Page[schemas.AccountComment])
async def list_account_comments(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
) -> schemas.Page[schemas.AccountComment]:
    """List an account's comments on every chart, newest first, deleted ones included, as staff.

    Args:
        account_id: Account id.
        context: App context.
        principal: The caller.
        page: Zero-based page.

    Returns:
        schemas.Page[schemas.AccountComment]: The page.
    """
    principal.require_permission("comment.delete")
    page_size = context.constants.comments.page_size
    async with context.database.connection() as connection:
        if await accounts_db.get_account(connection, account_id) is None:
            raise not_found("error.account.not_found")
        rows, total = await comments_db.list_account_comments(
            connection, account_id, page, page_size
        )
        accounts = await accounts_db.get_accounts(connection, [account_id])
        tags = await account_tags.load(connection, [account_id], context.storage)
        charts = await charts_db.get_charts(
            connection, list({row.chart_id for row in rows if row.chart_id})
        )
    return schemas.Page[schemas.AccountComment](
        items=[
            schemas.AccountComment(
                comment=present.comment(
                    row, principal.sonolus_id, True, accounts, tags, context.storage
                ),
                chart=(
                    present.chart(charts[row.chart_id], context.storage, show_deleted=True)
                    if row.chart_id in charts and listable(principal, charts[row.chart_id])
                    else None
                ),
            )
            for row in rows
        ],
        page=page,
        page_count=present.page_count(total, page_size),
    )


@router.put("/accounts/{account_id}/ban", status_code=204)
async def ban_account(
    account_id: str,
    body: BanRequest,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Ban an account, ending its sessions and app access.

    Args:
        account_id: Account id.
        body: Ban options.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("account.ban")
    if body.delete:
        principal.require_permission("account.delete")
    async with context.database.transaction() as connection:
        target = await _target_account(connection, account_id)
        await _check_staff_target(connection, principal, target)
        previous = await accounts_db.set_banned(connection, account_id, True)
        if body.delete:
            await accounts_db.set_pending_deletion(connection, account_id, True)
        await sessions_db.delete_all_sessions(connection, account_id)
        await oauth_db.revoke_all_for_account(connection, account_id)
        await account_collaborations.remove_all(connection, principal, account_id)
        await staff_log.record(
            context,
            connection,
            principal,
            "ban",
            "account",
            account_id,
            str(previous),
            "True",
        )
        if not previous:
            await notify.send(
                connection,
                principal.sonolus_id,
                account_id,
                "account_banned",
                {"deletion": body.delete},
            )
    return Response(status_code=204)


@router.delete("/accounts/{account_id}/ban", status_code=204)
async def unban_account(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Unban an account, cancel its pending deletion and restore its collaborations.

    Args:
        account_id: Account id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("account.ban")
    async with context.database.transaction() as connection:
        target = await _target_account(connection, account_id)
        await _check_staff_target(connection, principal, target)
        previous = await accounts_db.set_banned(connection, account_id, False)
        await accounts_db.set_pending_deletion(connection, account_id, False)
        await account_collaborations.restore_all(connection, account_id)
        await staff_log.record(
            context,
            connection,
            principal,
            "ban",
            "account",
            account_id,
            str(previous),
            "False",
        )
    return Response(status_code=204)


@router.delete("/accounts/{account_id}", status_code=204)
async def delete_account(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Delete an account and everything it stored right away, skipping the deletion grace period.

    Args:
        account_id: Account id.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("account.hard_delete")
    async with context.database.connection() as connection:
        target = await _target_account(connection, account_id)
        await _check_staff_target(connection, principal, target)
    if not await purge.purge_account(context, account_id):
        raise not_found("error.account.not_found")
    async with context.database.connection() as connection:
        await staff_log.record(
            context,
            connection,
            principal,
            "account_delete",
            "account",
            account_id,
            f"{target.sonolus_username}#{target.sonolus_handle}",
            None,
        )
    return Response(status_code=204)


@router.get("/accounts/{account_id}/permissions", response_model=list[schemas.PermissionGrant])
async def list_permissions(
    account_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
) -> list[schemas.PermissionGrant]:
    """List an account's staff permissions.

    Args:
        account_id: Account id.
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.PermissionGrant]: The grants.
    """
    principal.require_permission("staff.manage")
    async with context.database.connection() as connection:
        await _target_account(connection, account_id)
        grants = await permissions_db.list_grants(connection, account_id)
    granted = {grant.permission for grant in grants}
    items = [
        schemas.PermissionGrant(
            permission=grant.permission,
            granted_by=grant.granted_by,
            granted_at=grant.granted_at,
            included_by=included_by(grant.permission, granted),
        )
        for grant in grants
    ]
    items += [
        schemas.PermissionGrant(permission=permission, included_by=included_by(permission, granted))
        for permission in effective_permissions(granted) - granted
    ]
    return sorted(items, key=lambda item: item.permission)


@router.put("/accounts/{account_id}/permissions/{permission}", status_code=204)
async def grant_permission(
    account_id: str,
    permission: StaffPermission,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Grant a staff permission the caller holds.

    Args:
        account_id: Account id.
        permission: Permission name.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("staff.manage")
    principal.require_permission(permission)
    async with context.database.transaction() as connection:
        target = await _target_account(connection, account_id)
        await _check_staff_target(connection, principal, target)
        if await permissions_db.grant_permission(
            connection, account_id, permission, principal.sonolus_id
        ):
            await staff_log.record(
                context,
                connection,
                principal,
                "permission_grant",
                "account",
                account_id,
                None,
                permission,
            )
    return Response(status_code=204)


@router.delete("/accounts/{account_id}/permissions/{permission}", status_code=204)
async def revoke_permission(
    account_id: str,
    permission: StaffPermission,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Revoke a staff permission's own grant.

    One a granted role or permission also includes stays in effect through it, so revoking both
    works in any order.

    Args:
        account_id: Account id.
        permission: Permission name.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("staff.manage")
    principal.require_permission(permission)
    async with context.database.transaction() as connection:
        target = await _target_account(connection, account_id)
        await _check_staff_target(connection, principal, target)
        if await permissions_db.revoke_permission(connection, account_id, permission):
            await staff_log.record(
                context,
                connection,
                principal,
                "permission_revoke",
                "account",
                account_id,
                permission,
                None,
            )
    return Response(status_code=204)


def _require_grantable(badge: str) -> None:
    """Reject badges staff can't grant through the API: automatic and script-only ones.

    Args:
        badge: Badge name.
    """
    definition = BADGES.get(badge)
    if definition is None or definition.kind != "grantable":
        raise bad_request("error.badge.not_grantable", badge=badge)


@router.get("/permissions", response_model=list[schemas.PermissionInfo])
async def list_permission_catalog() -> list[schemas.PermissionInfo]:
    """List every staff permission with its description key, roles first.

    Returns:
        list[schemas.PermissionInfo]: The permissions.
    """
    roles = list(ROLE_PERMISSIONS)
    singles = sorted(ALL_STAFF_PERMISSIONS - frozenset(roles))
    return [
        schemas.PermissionInfo(
            permission=permission,
            description_key=permission_description_key(permission),
            role=permission in ROLE_PERMISSIONS,
            includes=sorted(PERMISSION_INCLUDES.get(permission, frozenset())),
        )
        for permission in roles + singles
    ]


@router.get("/staff/accounts", response_model=list[schemas.ElevatedAccount])
async def list_elevated_accounts(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
) -> list[schemas.ElevatedAccount]:
    """List every account holding staff permissions, by username.

    Args:
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.ElevatedAccount]: The accounts with what they were granted.
    """
    principal.require_permission("staff.manage")
    async with context.database.connection() as connection:
        elevated = await permissions_db.list_elevated(connection)
        ids = list(elevated)
        accounts = await accounts_db.get_accounts(connection, ids)
        tags = await account_tags.load(connection, ids, context.storage)
    items = [
        schemas.ElevatedAccount(
            account=present.tagged_account(accounts[account_id], tags, context.storage),
            permissions=elevated[account_id],
        )
        for account_id in ids
        if account_id in accounts
    ]
    return sorted(items, key=lambda item: item.account.username.lower())


@router.put("/accounts/{account_id}/badges/{badge}", status_code=204)
async def grant_badge(
    account_id: str,
    badge: str,
    body: BadgeGrant,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Give an account a grantable badge, or change its level.

    Args:
        account_id: Account id.
        badge: Badge name.
        body: Badge level.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("badge.manage")
    _require_grantable(badge)
    max_level = BADGES[badge].max_level
    if not 1 <= body.level <= max_level:
        raise bad_request("error.badge.level_out_of_range", min=1, max=max_level)
    async with context.database.transaction() as connection:
        target = await _target_account(connection, account_id)
        await _check_staff_target(connection, principal, target)
        previous = await badges_db.set_badge(
            connection, account_id, badge, body.level, principal.sonolus_id
        )
        if previous != body.level:
            await staff_log.record(
                context,
                connection,
                principal,
                "badge_grant",
                "account",
                account_id,
                f"{badge}:{previous}" if previous is not None else None,
                f"{badge}:{body.level}",
            )
    return Response(status_code=204)


@router.delete("/accounts/{account_id}/badges/{badge}", status_code=204)
async def remove_badge(
    account_id: str,
    badge: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Take a grantable badge away from an account.

    Args:
        account_id: Account id.
        badge: Badge name.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("badge.manage")
    _require_grantable(badge)
    async with context.database.transaction() as connection:
        target = await _target_account(connection, account_id)
        await _check_staff_target(connection, principal, target)
        previous = await badges_db.remove_badge(connection, account_id, badge)
        if previous is not None:
            await staff_log.record(
                context,
                connection,
                principal,
                "badge_revoke",
                "account",
                account_id,
                f"{badge}:{previous}",
                None,
            )
    return Response(status_code=204)


@router.post("/notifications", status_code=201, response_model=schemas.Notification)
async def send_notification(
    body: SendNotification,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> schemas.Notification:
    """Send a notification to an account or a chart's owner.

    Args:
        body: The notification.
        context: App context.
        principal: The caller.

    Returns:
        schemas.Notification: The sent notification.
    """
    principal.require_permission("notification.send")
    limits = context.constants.text.max_lengths
    if len(body.title) > limits["notification_title"]:
        raise bad_request("error.text.too_long", field="title", limit=limits["notification_title"])
    if body.content is not None and len(body.content) > limits["notification_content"]:
        raise bad_request(
            "error.text.too_long", field="content", limit=limits["notification_content"]
        )
    async with context.database.connection() as connection:
        recipient = body.account_id
        if body.chart_id is not None:
            check_chart_id(body.chart_id)
            chart = await charts_db.get_chart(connection, body.chart_id)
            if chart is None:
                raise not_found("error.chart.not_found")
            recipient = chart.author
        if recipient is None:
            raise bad_request("error.notification.no_recipient")
        row = await notifications_db.create_notification(
            connection, recipient, body.severity, title=body.title, content=body.content
        )
    if row is None:
        raise not_found("error.account.not_found")
    return present.notification(row)


@router.get("/staff-actions", response_model=schemas.Page[schemas.StaffAction])
async def list_staff_actions(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
    actor_id: str | None = None,
    action: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> schemas.Page[schemas.StaffAction]:
    """List logged staff actions, newest first.

    Args:
        context: App context.
        principal: The caller.
        page: Zero-based page.
        actor_id: Only actions by this account.
        action: Only this action name.
        target_type: Only this kind of target.
        target_id: Only this target.
        since: Only actions at or after this time.
        until: Only actions before this time.

    Returns:
        schemas.Page[schemas.StaffAction]: The page.
    """
    principal.require_permission("staff.log")
    page_size = context.constants.staff_actions.page_size
    async with context.database.connection() as connection:
        rows, total = await staff_actions_db.list_actions(
            connection,
            page,
            page_size,
            actor_id,
            action,
            target_type,
            target_id,
            since,
            until,
        )
        actors = await accounts_db.get_accounts(
            connection, [row.actor_id for row in rows if row.actor_id]
        )
    return schemas.Page[schemas.StaffAction](
        items=[
            schemas.StaffAction(
                id=row.id,
                actor=(
                    present.account_summary(actors[row.actor_id])
                    if row.actor_id in actors
                    else None
                ),
                via_admin_key=row.via_admin_key,
                action=row.action,
                target_type=row.target_type,
                target_id=row.target_id,
                previous_value=row.previous_value,
                new_value=row.new_value,
                created_at=row.created_at,
            )
            for row in rows
        ],
        page=page,
        page_count=present.page_count(total, page_size),
    )
