from dataclasses import dataclass, field

from app import public_assets
from app.auth.catalog import SCOPE_DESCRIPTIONS, SCOPE_PARENTS
from app.badges import BADGES, automatic_badges, display_order, image_asset
from app.database.accounts import AccountRow
from app.database.badges import BadgeRow
from app.database.charts import ChartRow
from app.database.collaborators import InviteRow
from app.database.comments import CommentRow
from app.database.leaderboards import RecordRow
from app.database.notifications import NotificationRow
from app.database.ownership import OfferRow
from app.database.resources import ResourceRow
from app.database.reviews import ReviewRow, RevisionRow
from app.database.visibility_changes import VisibilityChangeRow
from app.models import schemas
from app.services import resource_files
from app.services.discord_bot import ChartSummary
from app.services.storage import Storage


@dataclass(frozen=True)
class AccountTags:
    """Staff permissions and badges of the accounts shown next to some content.

    Attributes:
        permissions: Staff permissions keyed by account id.
        badges: Badges keyed by account id.
    """

    permissions: dict[str, frozenset[str]] = field(default_factory=dict)
    badges: dict[str, list[schemas.AccountBadge]] = field(default_factory=dict)


def badge_image(storage: Storage, badge: str, level: int) -> str:
    """Build the public URL of a badge level's image.

    Args:
        storage: Storage client.
        badge: Badge name.
        level: Badge level.

    Returns:
        str: The URL, or an empty string when the image is missing.
    """
    path = image_asset(badge, level)
    ref = public_assets.file_ref(storage, path) if path else None
    return ref.url if ref else ""


def account_badges(
    rows: list[BadgeRow], permissions: frozenset[str], storage: Storage
) -> list[schemas.AccountBadge]:
    """Build the badges of one account: granted ones plus the staff badge its permissions give.

    Args:
        rows: The account's granted badge rows.
        permissions: The account's staff permissions.
        storage: Storage client.

    Returns:
        list[schemas.AccountBadge]: The badges in catalog order, skipping any this version
            doesn't define.
    """
    levels = {row.badge: row.level for row in rows if row.badge in BADGES}
    for badge in automatic_badges(permissions):
        levels.setdefault(badge, 1)
    return [
        schemas.AccountBadge(
            badge=badge,
            level=level,
            image=badge_image(storage, badge, level),
            name_key=BADGES[badge].name_key,
            description_key=BADGES[badge].description_key,
        )
        for badge, level in sorted(levels.items(), key=lambda item: display_order(item[0]))
    ]


def account_summary(account: AccountRow) -> schemas.AccountSummary:
    """Build a short account reference.

    Args:
        account: Account row.

    Returns:
        schemas.AccountSummary: The reference.
    """
    return schemas.AccountSummary(
        id=account.sonolus_id,
        handle=account.sonolus_handle,
        username=account.sonolus_username,
    )


def _image(
    storage: Storage, sonolus_id: str, kind: str, file_hash: str | None
) -> schemas.ImageRef | None:
    """Build an avatar or banner reference.

    Args:
        storage: Storage client.
        sonolus_id: Account id.
        kind: ``profile`` or ``banner``.
        file_hash: Stored image hash.

    Returns:
        schemas.ImageRef | None: The reference, or None without an image.
    """
    if not file_hash:
        return None
    key = f"{sonolus_id}/{kind}/{file_hash}"
    return schemas.ImageRef(
        hash=file_hash,
        url=storage.public_url(key),
        webp_url=storage.public_url(key + "_webp"),
    )


def public_account(
    account: AccountRow,
    permissions: frozenset[str],
    badges: list[schemas.AccountBadge],
    storage: Storage,
) -> schemas.PublicAccount:
    """Build a public profile.

    Args:
        account: Account row.
        permissions: The account's staff permissions.
        badges: The account's badges.
        storage: Storage client.

    Returns:
        schemas.PublicAccount: The profile.
    """
    return schemas.PublicAccount(
        id=account.sonolus_id,
        handle=account.sonolus_handle,
        username=account.sonolus_username,
        description=account.description,
        avatar=_image(storage, account.sonolus_id, "profile", account.profile_hash),
        banner=_image(storage, account.sonolus_id, "banner", account.banner_hash),
        banned=account.banned,
        permissions=sorted(permissions),
        badges=badges,
        created_at=account.created_at,
        pending_deletion=account.deleted_at is not None,
        followers=account.follower_count,
        following=account.following_count,
    )


def chart_file_key(chart: ChartRow, file_hash: str) -> str:
    """Storage key of a chart file.

    Args:
        chart: Chart row.
        file_hash: File hash.

    Returns:
        str: The key.
    """
    return f"{chart.storage_owner}/{chart.id}/{file_hash}"


def collaborator_invite(invite: InviteRow, storage: Storage) -> schemas.CollaboratorInvite:
    """Build a collaboration invite.

    Args:
        invite: Invite row.
        storage: Storage client.

    Returns:
        schemas.CollaboratorInvite: The invite.
    """
    inviter = (
        schemas.AccountSummary(
            id=invite.invited_by, handle=invite.inviter_handle, username=invite.inviter_username
        )
        if invite.invited_by is not None
        and invite.inviter_handle is not None
        and invite.inviter_username is not None
        else None
    )
    return schemas.CollaboratorInvite(
        id=invite.id,
        chart_id=invite.chart_id,
        chart_title=invite.chart_title,
        account_id=invite.sonolus_id,
        permissions=invite.permissions,
        inviter=inviter,
        jacket=storage.public_url(
            f"{invite.storage_owner}/{invite.chart_id}/{invite.jacket_file_hash}"
        ),
        created_at=invite.created_at,
        expires_at=invite.expires_at,
    )


def ownership_offer(offer: OfferRow, storage: Storage) -> schemas.OwnershipOffer:
    """Build an ownership offer.

    Args:
        offer: Offer row.
        storage: Storage client.

    Returns:
        schemas.OwnershipOffer: The offer.
    """
    return schemas.OwnershipOffer(
        chart_id=offer.chart_id,
        chart_title=offer.chart_title,
        jacket=storage.public_url(
            f"{offer.storage_owner}/{offer.chart_id}/{offer.jacket_file_hash}"
        ),
        owner=schemas.AccountSummary(
            id=offer.from_id, handle=offer.from_handle, username=offer.from_username
        ),
        account_id=offer.to_id,
        created_at=offer.created_at,
        expires_at=offer.expires_at,
    )


def _file(storage: Storage, chart: ChartRow, file_hash: str | None) -> schemas.FileRef | None:
    """Build a chart file reference.

    Args:
        storage: Storage client.
        chart: Chart row.
        file_hash: File hash.

    Returns:
        schemas.FileRef | None: The reference, or None without a file.
    """
    if not file_hash:
        return None
    return schemas.FileRef(hash=file_hash, url=storage.public_url(chart_file_key(chart, file_hash)))


def chart_files(chart: ChartRow, storage: Storage) -> schemas.ChartFiles:
    """Build a chart's file references.

    Args:
        chart: Chart row.
        storage: Storage client.

    Returns:
        schemas.ChartFiles: The files.
    """
    required = {
        "jacket": chart.jacket_file_hash,
        "music": chart.music_file_hash,
        "chart": chart.chart_file_hash,
        "background_v1": chart.background_v1_file_hash,
        "background_v3": chart.background_v3_file_hash,
    }
    files = {
        name: schemas.FileRef(
            hash=file_hash, url=storage.public_url(chart_file_key(chart, file_hash))
        )
        for name, file_hash in required.items()
    }
    return schemas.ChartFiles(
        jacket=files["jacket"],
        music=files["music"],
        chart=files["chart"],
        background_v1=files["background_v1"],
        background_v3=files["background_v3"],
        preview=_file(storage, chart, chart.preview_file_hash),
        background=_file(storage, chart, chart.background_file_hash),
    )


def chart(
    row: ChartRow, storage: Storage, show_deleted: bool = False, show_notice: bool = False
) -> schemas.Chart:
    """Build a chart.

    Args:
        row: Chart row.
        storage: Storage client.
        show_deleted: Whether to include the soft-deletion time.
        show_notice: Whether to include the moderator notice.

    Returns:
        schemas.Chart: The chart.
    """
    return schemas.Chart(
        id=row.id,
        title=row.title,
        artists=row.artists,
        description=row.description,
        tags=row.tags,
        custom_tags=row.custom_tags,
        revision=row.revision,
        difficulty=row.difficulty,
        notice=row.notice if show_notice else None,
        rating=row.rating,
        status=row.status,
        chart_tier=row.chart_tier,
        owner=schemas.AccountSummary(
            id=row.author, handle=row.author_handle, username=row.author_username
        ),
        credited=[
            schemas.AccountSummary(id=item.id, handle=item.handle, username=item.username)
            for item in row.credited
        ],
        chart_permissions=row.member_permissions,
        charter=row.charter,
        like_count=row.like_count,
        comment_count=row.comment_count,
        liked=row.liked,
        files=chart_files(row, storage),
        created_at=row.created_at,
        updated_at=row.updated_at,
        published_at=row.published_at,
        scheduled_publish=row.scheduled_publish,
        deleted_at=row.deleted_at if show_deleted else None,
        owner_pending_deletion=(row.account_deleted_at is not None if show_deleted else False),
    )


def tagged_account(
    account: AccountRow, tags: AccountTags, storage: Storage
) -> schemas.TaggedAccount:
    """Build an account reference with its avatar, tag flags and badges.

    Args:
        account: Account row.
        tags: Staff permissions and badges keyed by account id.
        storage: Storage client.

    Returns:
        schemas.TaggedAccount: The reference.
    """
    return schemas.TaggedAccount(
        id=account.sonolus_id,
        handle=account.sonolus_handle,
        username=account.sonolus_username,
        avatar=_image(storage, account.sonolus_id, "profile", account.profile_hash),
        banned=account.banned,
        permissions=sorted(tags.permissions.get(account.sonolus_id, frozenset())),
        badges=tags.badges.get(account.sonolus_id, []),
    )


def record(
    row: RecordRow,
    storage: Storage,
    viewer_id: str | None,
    accounts: dict[str, AccountRow],
    tags: AccountTags,
) -> schemas.LeaderboardRecord:
    """Build a leaderboard record.

    Args:
        row: Record row.
        storage: Storage client.
        viewer_id: Viewer account id.
        accounts: Submitting accounts keyed by id.
        tags: Staff permissions and badges keyed by account id.

    Returns:
        schemas.LeaderboardRecord: The record.
    """
    submitter = accounts.get(row.submitter)
    return schemas.LeaderboardRecord(
        id=row.id,
        chart_id=row.chart_id,
        submitter=tagged_account(submitter, tags, storage) if submitter else None,
        display_name=row.display_name,
        engine=row.engine,
        grade=row.grade,
        perfect=row.nperfect,
        great=row.ngreat,
        good=row.ngood,
        miss=row.nmiss,
        arcade_score=row.arcade_score,
        accuracy_score=row.accuracy_score,
        speed=row.speed,
        replay=schemas.ReplayFiles(
            data=schemas.FileRef(
                hash=row.replay_data_hash,
                url=storage.public_url(row.replay_prefix + row.replay_data_hash),
            ),
            configuration=schemas.FileRef(
                hash=row.replay_config_hash,
                url=storage.public_url(row.replay_prefix + row.replay_config_hash),
            ),
        ),
        is_own=viewer_id is not None and viewer_id == row.submitter,
        created_at=row.created_at,
    )


@dataclass
class CommentContext:
    """What a comment list knows beyond the comments themselves.

    Attributes:
        quotes: Replied comments keyed by id.
        reply_counts: Replies per comment id.
        blocked: Accounts the viewer blocked.
    """

    quotes: dict[int, CommentRow] = field(default_factory=dict)
    reply_counts: dict[int, int] = field(default_factory=dict)
    blocked: set[str] = field(default_factory=set)


def comment_quote(row: CommentRow, can_moderate: bool, blocked: set[str]) -> schemas.CommentQuote:
    """Build the quote of a replied comment.

    Args:
        row: The replied comment.
        can_moderate: Whether the viewer may see deleted comments.
        blocked: Accounts the viewer blocked.

    Returns:
        schemas.CommentQuote: The quote.
    """
    deleted = row.deleted_at is not None
    author = (
        schemas.AccountSummary(
            id=row.commenter, handle=row.commenter_handle, username=row.commenter_username
        )
        if row.commenter and row.commenter_handle is not None and row.commenter_username
        else None
    )
    return schemas.CommentQuote(
        id=row.id,
        author=author,
        content=row.content if (not deleted or can_moderate) else None,
        deleted=deleted,
        blocked=row.commenter in blocked if row.commenter else False,
    )


def comment(
    row: CommentRow,
    viewer_id: str | None,
    can_moderate: bool,
    accounts: dict[str, AccountRow],
    tags: AccountTags,
    storage: Storage,
    extra: CommentContext | None = None,
) -> schemas.Comment:
    """Build a comment, hiding deleted text from non-moderators.

    Args:
        row: Comment row.
        viewer_id: Viewer account id.
        can_moderate: Whether the viewer may see deleted comments.
        accounts: Commenting accounts keyed by id.
        tags: Staff permissions and badges keyed by account id.
        storage: Storage client.
        extra: Quotes, reply counts and blocks, None for none.

    Returns:
        schemas.Comment: The comment.
    """
    extra = extra or CommentContext()
    deleted = row.deleted_at is not None
    author = accounts.get(row.commenter) if row.commenter else None
    quoted = extra.quotes.get(row.reply_to_id) if row.reply_to_id is not None else None
    return schemas.Comment(
        id=row.id,
        chart_id=row.chart_id or "",
        author=tagged_account(author, tags, storage) if author else None,
        content=row.content if (not deleted or can_moderate) else None,
        deleted=deleted,
        is_own=viewer_id is not None and viewer_id == row.commenter,
        blocked=row.commenter in extra.blocked if row.commenter else False,
        reply_to=comment_quote(quoted, can_moderate, extra.blocked) if quoted else None,
        reply_count=extra.reply_counts.get(row.id, 0),
        created_at=row.created_at,
        deleted_at=row.deleted_at,
    )


def notification(row: NotificationRow) -> schemas.Notification:
    """Build a notification.

    Args:
        row: Notification row.

    Returns:
        schemas.Notification: The notification.
    """
    return schemas.Notification(
        id=row.id,
        template=row.template,
        params=row.params,
        severity=row.severity,
        title=row.title,
        content=row.content,
        is_read=row.is_read,
        created_at=row.created_at,
    )


def resource(row: ResourceRow, storage: Storage, current_version: int) -> schemas.Resource:
    """Build a resource with download locations for its files.

    Args:
        row: Resource row.
        storage: Object storage.
        current_version: Sonolus version its kind is on now.

    Returns:
        schemas.Resource: The resource.
    """
    prefix = resource_files.row_prefix(row)

    def located(digest: str) -> schemas.ResourceFile:
        return schemas.ResourceFile(hash=digest, url=storage.public_url(prefix + digest))

    owner = (
        schemas.AccountSummary(
            id=row.owner_id, handle=row.owner_handle, username=row.owner_username
        )
        if row.owner_id and row.owner_handle is not None and row.owner_username is not None
        else None
    )
    return schemas.Resource(
        id=row.id,
        kind=row.kind,
        name=row.name,
        official=row.official,
        outdated=row.version != current_version,
        version=row.version,
        title=row.title,
        subtitle=row.subtitle,
        description=row.description,
        author=(row.author or "") if row.official else f"{row.owner_username}#{row.owner_handle}",
        owner=owner,
        thumbnail=located(row.files["thumbnail"]),
        files={name: located(digest) for name, digest in row.files.items() if name != "thumbnail"},
        settings=row.settings,
        tags=[schemas.ResourceTag.model_validate(tag) for tag in row.tags],
        aliases=row.aliases,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def page_count(total: int, page_size: int) -> int:
    """Number of pages for a total.

    Args:
        total: Total items.
        page_size: Items per page.

    Returns:
        int: Page count.
    """
    return (total + page_size - 1) // page_size if page_size > 0 else 0


def chart_review(row: ReviewRow) -> schemas.ChartReview:
    """Build a chart review.

    Args:
        row: Review row.

    Returns:
        schemas.ChartReview: The review.
    """
    return schemas.ChartReview(
        reviewer=schemas.AccountSummary(
            id=row.reviewer_id, handle=row.reviewer_handle, username=row.reviewer_username
        ),
        note=row.note,
        created_at=row.created_at,
    )


def visibility_change(row: VisibilityChangeRow) -> schemas.ChartVisibilityChange:
    """Build a visibility change.

    Args:
        row: Visibility change row.

    Returns:
        schemas.ChartVisibilityChange: The change.
    """
    actor = None
    if row.actor_id and row.actor_handle is not None and row.actor_username is not None:
        actor = schemas.AccountSummary(
            id=row.actor_id, handle=row.actor_handle, username=row.actor_username
        )
    return schemas.ChartVisibilityChange(
        kind=row.kind,
        previous_status=row.previous_status,
        status=row.status,
        previous_publish_at=row.previous_publish_at,
        publish_at=row.publish_at,
        actor=actor,
        via_admin_key=row.via_admin_key,
        by_staff=row.by_staff,
        notice=row.notice,
        created_at=row.created_at,
    )


def chart_revisions(
    revisions: list[RevisionRow], reviews: list[ReviewRow], changes: list[VisibilityChangeRow]
) -> list[schemas.ChartRevision]:
    """Build a chart's revisions with their reviews and visibility changes.

    Args:
        revisions: Revision rows, newest first.
        reviews: Review rows of the chart.
        changes: Visibility change rows of the chart, oldest first.

    Returns:
        list[schemas.ChartRevision]: The revisions, newest first.
    """
    by_revision: dict[int, list[schemas.ChartReview]] = {}
    for review in reviews:
        by_revision.setdefault(review.revision, []).append(chart_review(review))
    changes_by_revision: dict[int, list[schemas.ChartVisibilityChange]] = {}
    for change in changes:
        changes_by_revision.setdefault(change.revision, []).append(visibility_change(change))
    return [
        schemas.ChartRevision(
            revision=revision.revision,
            changes=revision.changes,
            created_at=revision.created_at,
            reviews=by_revision.get(revision.revision, []),
            visibility_changes=changes_by_revision.get(revision.revision, []),
            requested_by=schemas.AccountSummary(
                id=revision.requester_id,
                handle=revision.requester_handle,
                username=revision.requester_username,
            )
            if revision.requester_id is not None
            and revision.requester_handle is not None
            and revision.requester_username is not None
            else None,
            requested_by_admin_key=revision.requested_by_admin_key,
        )
        for revision in revisions
    ]


def discord_chart(row: ChartRow, storage: Storage) -> ChartSummary:
    """Build the chart details Discord messages use.

    Args:
        row: Chart row.
        storage: Storage client.

    Returns:
        ChartSummary: The summary.
    """
    return ChartSummary(
        row.id,
        row.title,
        row.artists,
        row.charter_full,
        storage.public_url(chart_file_key(row, row.jacket_file_hash)),
    )


def scope_info(scope: str) -> schemas.ScopeInfo:
    """Describe a known OAuth scope.

    Args:
        scope: Scope name.

    Returns:
        schemas.ScopeInfo: The scope, its description and its parent.
    """
    return schemas.ScopeInfo(
        scope=scope, description=SCOPE_DESCRIPTIONS[scope], parent=SCOPE_PARENTS.get(scope)
    )
