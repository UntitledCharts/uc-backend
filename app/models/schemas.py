from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, field_validator

from app.difficulties import Difficulty

ItemT = TypeVar("ItemT")


def decimal_number(value: Decimal) -> int | float:
    """Serialize a decimal as a JSON number.

    Args:
        value: The decimal.

    Returns:
        int | float: An int when integral, otherwise a float.
    """
    return int(value) if value == value.to_integral_value() else float(value)


Number = Annotated[
    Decimal, PlainSerializer(decimal_number, return_type=int | float, when_used="json")
]


class Schema(BaseModel):
    """Base for request and response bodies.

    Attributes:
        model_config: Rejects unknown request fields.
    """

    model_config = ConfigDict(extra="forbid")

    @field_validator("*")
    @classmethod
    def _no_nul(cls, value: object) -> object:
        """Reject text containing NUL, which PostgreSQL can't store.

        Args:
            value: Field value.

        Returns:
            object: The value, unchanged.
        """
        texts = value if isinstance(value, list) else [value]
        if any(isinstance(text, str) and "\x00" in text for text in texts):
            raise ValueError("text can't contain NUL")
        return value


class FileRef(Schema):
    """A stored file.

    Attributes:
        hash: File hash.
        url: Public URL.
    """

    hash: str
    url: str


class ImageRef(FileRef):
    """A stored profile image.

    Attributes:
        webp_url: Public URL of the WEBP variant.
    """

    webp_url: str


class Page(Schema, Generic[ItemT]):
    """One page of a listing.

    Attributes:
        items: Items on this page.
        page: Zero-based page number.
        page_count: Total number of pages.
    """

    items: list[ItemT]
    page: int
    page_count: int


class AccountSummary(Schema):
    """Short account reference.

    Attributes:
        id: Sonolus account id.
        handle: Sonolus handle.
        username: Sonolus display name.
    """

    id: str
    handle: int
    username: str


class AccountBadge(Schema):
    """A badge an account holds.

    Attributes:
        badge: Badge name.
        level: Badge level.
        image: Image URL of the badge at this level.
        name_key: Localization key of the badge name.
        description_key: Localization key of the badge description.
    """

    badge: str
    level: int
    image: str
    name_key: str
    description_key: str


class BadgeLevel(Schema):
    """One level of a badge.

    Attributes:
        level: Level number.
        image: Image URL of the badge at this level.
    """

    level: int
    image: str


class OfficialTagInfo(Schema):
    """A tag charts can be given from the official list.

    Attributes:
        tag: The tag as stored on charts and used in tag queries.
        name_key: Localization key of the tag's display name.
        description_key: Localization key of the tag's description.
        manual: Whether owners and staff choose it; otherwise only the server sets it.
        warning: Whether it's shown as a warning, right after the difficulty.
        exclusive_with: Tags a chart can't have together with this one.
        sonolus_server_translation: Sonolus's own text for the name, such as ``#GIMMICK``, for the
            Sonolus server to show as is; None without one.
    """

    tag: str
    name_key: str
    description_key: str
    manual: bool
    warning: bool
    exclusive_with: list[str]
    sonolus_server_translation: str | None = None


class ChartReview(Schema):
    """A reviewer's review of one chart revision.

    Attributes:
        reviewer: The reviewing account.
        note: The reviewer's note, None without one.
        created_at: When the review was added or last replaced.
    """

    reviewer: AccountSummary
    note: str | None = None
    created_at: datetime


class ChartVisibilityChange(Schema):
    """One change to a chart's visibility or scheduled publish.

    Attributes:
        kind: ``status`` for a visibility change, ``schedule`` for a scheduled publish set, moved
            or cancelled, ``scheduled_publish`` when the schedule made the chart public.
        previous_status: Visibility before a status change.
        status: Visibility after a status change.
        previous_publish_at: Scheduled publish time before a schedule change.
        publish_at: Scheduled publish time after a schedule change, None when cancelled.
        actor: Account that made it, None for the admin key, the schedule or a deleted account.
        via_admin_key: Whether the admin key made it.
        by_staff: Whether staff made it through staff power.
        notice: Moderator notice written with it, None without one.
        created_at: When it happened.
    """

    kind: Literal["status", "schedule", "scheduled_publish"]
    previous_status: str | None = None
    status: str | None = None
    previous_publish_at: datetime | None = None
    publish_at: datetime | None = None
    actor: AccountSummary | None = None
    via_admin_key: bool
    by_staff: bool
    notice: str | None = None
    created_at: datetime


class ChartRevision(Schema):
    """One revision of a chart with its reviews and visibility changes.

    Attributes:
        revision: Revision number, from 1 at upload.
        changes: What changed since the previous revision, empty for the upload: any of rating,
            difficulty, tags, title, artists, chart, audio, preview, jacket and background, or
            needs_review for one staff started only to have the chart reviewed again.
        created_at: When the revision started.
        reviews: Reviews of this revision, oldest first.
        visibility_changes: Visibility and schedule changes made while this revision was current,
            oldest first.
        requested_by: Staff account that marked it as needing review, None otherwise.
        requested_by_admin_key: Whether the admin key marked it as needing review.
    """

    revision: int
    changes: list[str]
    created_at: datetime
    reviews: list[ChartReview]
    visibility_changes: list[ChartVisibilityChange]
    requested_by: AccountSummary | None = None
    requested_by_admin_key: bool = False


class BadgeInfo(Schema):
    """A badge accounts can be given.

    Attributes:
        badge: Badge name.
        max_level: Highest level it can be granted at.
        name_key: Localization key of the badge name.
        description_key: Localization key of the badge description.
        kind: ``automatic`` when staff permissions give it, ``script`` when only a server
            script grants it, ``grantable`` when badge.manage holders can grant it.
        levels: Every level with its image.
    """

    badge: str
    max_level: int
    name_key: str
    description_key: str
    kind: Literal["automatic", "script", "grantable"]
    levels: list[BadgeLevel]


class TaggedAccount(AccountSummary):
    """Account reference with the flags clients show as tags.

    Attributes:
        avatar: Avatar image, if set.
        banned: Whether the account is banned.
        permissions: Staff permissions the account holds.
        badges: Badges the account holds.
    """

    avatar: ImageRef | None = None
    banned: bool
    permissions: list[str]
    badges: list[AccountBadge]


class PublicAccount(AccountSummary):
    """Public profile data.

    Attributes:
        description: Profile description.
        avatar: Avatar image.
        banner: Banner image.
        banned: Whether the account is banned.
        permissions: Staff permissions the account holds.
        badges: Badges the account holds.
        created_at: Account creation time.
        pending_deletion: Whether the account is scheduled for deletion.
        followers: Accounts following it.
        following: Accounts it follows.
    """

    description: str | None = None
    avatar: ImageRef | None = None
    banner: ImageRef | None = None
    banned: bool
    permissions: list[str]
    badges: list[AccountBadge]
    created_at: datetime | None = None
    pending_deletion: bool
    followers: int = 0
    following: int = 0


class ChartFiles(Schema):
    """A chart's files.

    Attributes:
        jacket: Jacket image.
        music: Audio.
        chart: Gzipped next_sekai level data.
        preview: Preview audio.
        background: Uploaded background.
        background_v1: Generated v1 background.
        background_v3: Generated v3 background.
    """

    jacket: FileRef
    music: FileRef
    chart: FileRef
    preview: FileRef | None = None
    background: FileRef | None = None
    background_v1: FileRef
    background_v3: FileRef


class Chart(Schema):
    """A chart.

    Attributes:
        id: Chart id.
        title: Title.
        artists: Artists.
        description: Description.
        tags: Official tags.
        custom_tags: The owner's own tags, searched like the description.
        revision: Current revision number, from 1 at upload.
        difficulty: Difficulty name, None when not chosen yet.
        notice: Moderator notice to review before going public; only the owner, collaborators who
            manage visibility, staff who see hidden charts and staff who can write notices get it.
        rating: Difficulty rating.
        status: Visibility.
        chart_tier: Staff tier: 0 not picked, 1 staff pick, 2 Spotlight Chart.
        owner: Owning account.
        credited: Collaborators credited on the chart, earliest first.
        chart_permissions: The caller's chart permissions, on lists of the caller's own and shared
            charts only (every one for the owner).
        charter: Free-text charter name.
        like_count: Likes.
        comment_count: Comments, including deleted ones.
        liked: Whether the viewer liked it, when the viewer is logged in.
        files: Stored files.
        created_at: Upload time.
        updated_at: Last update time.
        published_at: First publish time.
        scheduled_publish: Scheduled publish time.
        deleted_at: Soft-deletion time, shown to staff only.
        owner_pending_deletion: Whether the owner's account is scheduled for deletion.
    """

    id: str
    title: str
    artists: str | None = None
    description: str | None = None
    tags: list[str]
    custom_tags: list[str]
    revision: int
    difficulty: Difficulty | None = None
    notice: str | None = None
    rating: Number
    status: Literal["PUBLIC", "UNLISTED", "PRIVATE"]
    chart_tier: int
    owner: AccountSummary
    credited: list[AccountSummary] = []
    chart_permissions: list[str] | None = None
    charter: str
    like_count: int
    comment_count: int
    liked: bool | None = None
    files: ChartFiles
    created_at: datetime | None = None
    updated_at: datetime | None = None
    published_at: datetime | None = None
    scheduled_publish: datetime | None = None
    deleted_at: datetime | None = None
    owner_pending_deletion: bool = False


class ChartViewer(Schema):
    """What the viewer may do with a chart.

    Attributes:
        is_owner: Whether the viewer owns the chart.
        chart_permissions: Collaborator permissions on this chart (every one for the owner).
        staff_permissions: Staff permissions usable on this chart.
    """

    is_owner: bool
    chart_permissions: list[str]
    staff_permissions: list[str]


class ChartDetails(Chart):
    """A chart with the viewer's permissions.

    Attributes:
        viewer: The viewer's permissions.
    """

    viewer: ChartViewer


class ScheduledChart(Schema):
    """Public data of a chart waiting to be published.

    Attributes:
        id: Chart id.
        title: Title.
        artists: Artists.
        charter: Free-text charter name.
        owner: Owning account.
        rating: Difficulty rating.
        jacket: Jacket image.
        background: Uploaded background.
        background_v3: Generated v3 background.
        scheduled_publish: Scheduled publish time.
    """

    id: str
    title: str
    artists: str | None = None
    charter: str
    owner: AccountSummary
    rating: Number
    jacket: FileRef
    background: FileRef | None = None
    background_v3: FileRef
    scheduled_publish: datetime


class Trends(Schema):
    """Seven-day activity of a chart, scaled to 1-100.

    Attributes:
        likes: Scaled running like totals, oldest first.
        comments: Scaled running comment totals, oldest first.
    """

    likes: list[int]
    comments: list[int]


class CommentQuote(Schema):
    """The comment a reply answers.

    Attributes:
        id: Comment id.
        author: Its author, None when the account is gone.
        content: Text, None when deleted unless the viewer may see deleted comments.
        deleted: Whether it was deleted.
        blocked: Whether the viewer blocked its author.
    """

    id: int
    author: AccountSummary | None = None
    content: str | None = None
    deleted: bool
    blocked: bool = False


class Comment(Schema):
    """A comment.

    Attributes:
        id: Comment id.
        chart_id: Chart id.
        author: Commenting account, None when deleted.
        content: Text, None when deleted unless the viewer may see deleted comments.
        deleted: Whether the comment was deleted.
        is_own: Whether the viewer wrote it.
        blocked: Whether the viewer blocked its author; clients collapse it.
        reply_to: The comment it answers, None when it isn't a reply or that comment is gone.
        reply_count: Comments answering it.
        created_at: Posting time.
        deleted_at: Deletion time.
    """

    id: int
    chart_id: str
    author: TaggedAccount | None = None
    content: str | None = None
    deleted: bool
    is_own: bool
    blocked: bool = False
    reply_to: CommentQuote | None = None
    reply_count: int = 0
    created_at: datetime
    deleted_at: datetime | None = None


class CommentLocation(Schema):
    """A comment and the page of its chart's comment list it's on.

    Attributes:
        comment: The comment.
        page: Zero-based page.
    """

    comment: Comment
    page: int


class ChartNotificationSettings(Schema):
    """Which notifications about one chart the account gets.

    Attributes:
        notifications: Template to whether it's sent for this chart.
    """

    notifications: dict[str, bool]


class CommentPage(Page[Comment]):
    """A page of comments.

    Attributes:
        can_moderate: Whether the viewer may delete any comment and sees deleted ones.
    """

    can_moderate: bool


class ReplayFiles(Schema):
    """A record's replay files.

    Attributes:
        data: Gzipped replay data.
        configuration: Gzipped replay configuration.
    """

    data: FileRef
    configuration: FileRef


class LeaderboardRecord(Schema):
    """A leaderboard record.

    Attributes:
        id: Record id.
        chart_id: Chart id.
        submitter: Submitting account.
        display_name: Name shown on the leaderboard.
        engine: Engine name.
        grade: Result grade.
        perfect: Perfect judgments.
        great: Great judgments.
        good: Good judgments.
        miss: Misses.
        arcade_score: Arcade score.
        accuracy_score: Accuracy score.
        speed: Playback speed, None for 1.0.
        replay: Replay files.
        is_own: Whether the viewer submitted it.
        created_at: Submission time.
    """

    id: int
    chart_id: str
    submitter: TaggedAccount | None = None
    display_name: str
    engine: str
    grade: str
    perfect: int
    great: int
    good: int
    miss: int
    arcade_score: int
    accuracy_score: int
    speed: Number | None = None
    replay: ReplayFiles
    is_own: bool
    created_at: datetime


class LeaderboardPage(Page[LeaderboardRecord]):
    """A page of a chart's leaderboard.

    Attributes:
        can_moderate: Whether the viewer may delete any record.
    """

    can_moderate: bool


class RecordDetails(Schema):
    """A record with its chart.

    Attributes:
        record: The record.
        chart: The chart.
        can_delete: Whether the viewer may delete the record.
    """

    record: LeaderboardRecord
    chart: Chart
    can_delete: bool


class GlobalRecord(Schema):
    """A record in a global listing.

    Attributes:
        record: The record.
        chart: The chart.
    """

    record: LeaderboardRecord
    chart: Chart


class AccountComment(Schema):
    """One of an account's comments with the chart it's on, for staff.

    Attributes:
        comment: The comment.
        chart: The chart, None when it's gone.
    """

    comment: Comment
    chart: Chart | None = None


class Notification(Schema):
    """A notification: a template clients render with its params, or custom text from staff.

    Attributes:
        id: Notification id.
        template: Template key, None for a custom notification.
        params: Values the template fills in.
        severity: critical, important, moderate or informational.
        title: Custom title, None for a template notification.
        content: Custom body text.
        is_read: Whether it was read.
        created_at: Sending time.
    """

    id: int
    template: str | None = None
    params: dict[str, Any] = {}
    severity: Literal["critical", "important", "moderate", "informational"]
    title: str | None = None
    content: str | None = None
    is_read: bool
    created_at: datetime


class NotificationPage(Page[Notification]):
    """A page of notifications.

    Attributes:
        total: Notifications matching the filter, counted in the same snapshot as the items.
        unread_count: Unread notifications in total.
        unread_critical: Unread critical notifications.
    """

    total: int
    unread_count: int
    unread_critical: int = 0


class Me(Schema):
    """The logged-in account.

    Attributes:
        account: Public profile.
        unread_notifications: Unread notifications.
        unread_critical_notifications: Unread critical notifications, which clients block on.
        upload_cooldown_until: Time before which the account can't upload.
    """

    account: PublicAccount
    unread_notifications: int
    unread_critical_notifications: int = 0
    upload_cooldown_until: datetime | None = None


class ProfileViewer(Schema):
    """How the logged-in viewer relates to a profile.

    Attributes:
        following: Whether the viewer follows the account.
        notify: Whether the viewer hears about its new charts.
        blocked: Whether the viewer blocked the account.
    """

    following: bool
    notify: bool
    blocked: bool


class Profile(Schema):
    """A public profile with its most liked charts.

    Attributes:
        account: Public profile.
        charts: Most liked public charts it owns.
        collaborations: Most liked public charts crediting it as a collaborator.
        viewer: The viewer's follow and block state, None when logged out or on their own profile.
    """

    account: PublicAccount
    charts: list[Chart]
    collaborations: list[Chart]
    viewer: ProfileViewer | None = None


class FollowEntry(Schema):
    """An account in a follower, following or block list.

    Attributes:
        account: The account.
        created_at: When the follow or block started.
        notify: Whether new charts are announced, only on the caller's own following list.
    """

    account: TaggedAccount
    created_at: datetime
    notify: bool | None = None


class FollowState(Schema):
    """The caller's follow of an account.

    Attributes:
        following: Whether the caller follows it.
        notify: Whether the caller hears about its new charts.
    """

    following: bool
    notify: bool


class InterestShare(Schema):
    """One interest by its share of the account's activity.

    Attributes:
        key: Level, difficulty name or account id.
        share: Share of the kind's weight, 0 to 1.
    """

    key: str
    share: float


class InterestLift(Schema):
    """One interest compared with the site average.

    Attributes:
        key: Tag name or staff tier.
        lift: How many times more often than average the account engages with it; below 1 for
            ones it avoids.
    """

    key: str
    lift: float


class CharterInterest(Schema):
    """A charter the account engages with.

    Attributes:
        account: The charter.
        share: Share of charter weight, 0 to 1.
    """

    account: AccountSummary
    share: float


class Interests(Schema):
    """What the site has learned about the caller's taste.

    Attributes:
        tracking: Whether interests are recorded; while off, nothing here is used.
        paused: Whether recording is paused because the account holds a staff permission.
        levels: Favourite levels.
        difficulties: Favourite difficulties.
        tags: Tags sought out or avoided the most.
        tiers: Staff tiers sought out or avoided.
        charters: Charters engaged with the most.
    """

    tracking: bool
    paused: bool
    levels: list[InterestShare]
    difficulties: list[InterestShare]
    tags: list[InterestLift]
    tiers: list[InterestLift]
    charters: list[CharterInterest]


class SkillLevel(Schema):
    """Best results on the charts of one level.

    Attributes:
        level: Chart level.
        charts: Charts played.
        cleared: Charts cleared.
        full_combos: Charts full combo'd.
        all_perfects: Charts all perfect'd.
    """

    level: int
    charts: int
    cleared: int
    full_combos: int
    all_perfects: int


class Skill(Schema):
    """The caller's estimated skill from their best result on each chart.

    Attributes:
        estimated_level: Highest level with enough charts cleared at it or harder, None before
            reaching any.
        typical_speed: Median playback speed, None without results.
        levels: Results by level.
    """

    estimated_level: int | None = None
    typical_speed: float | None = None
    levels: list[SkillLevel]


class HistorySearch(Schema):
    """A structured search a logged-out browser made.

    Attributes:
        tag_query: JSON official tag expression, as in the chart listing.
        min_rating: Lowest level.
        max_rating: Highest level.
        difficulty: Difficulty.
        chart_tiers: Comma-separated staff tiers.
    """

    tag_query: str | None = Field(default=None, max_length=4000)
    min_rating: int | None = None
    max_rating: int | None = None
    difficulty: Difficulty | None = None
    chart_tiers: str | None = Field(default=None, max_length=20)


class History(Schema):
    """What a logged-out browser recently looked at, kept on the device.

    Attributes:
        chart_ids: Charts looked at, oldest first; only the latest ones count.
        searches: Structured searches, oldest first; only the latest ones count.
    """

    chart_ids: list[Annotated[str, Field(max_length=64)]] = Field(default=[], max_length=200)
    searches: list[HistorySearch] = Field(default=[], max_length=100)


class AccountSettings(Schema):
    """The logged-in account's settings.

    Attributes:
        collaboration_invites: Whether others may invite the account to collaborate on charts.
        notifications: Every notification template people may turn off, to whether it's sent.
        interest_tracking: Whether interests are recorded and used for recommendations and
            promotions, and skill is shown.
    """

    collaboration_invites: bool
    notifications: dict[str, bool] = {}
    interest_tracking: bool = True


class AccountStats(Schema):
    """Activity statistics of an account.

    Attributes:
        liked_charts: Charts the account liked.
        comments: Comments the account wrote.
        charts_published: Public charts the account owns.
        likes_received: Likes on the account's charts.
        comments_received: Comments on the account's charts.
    """

    liked_charts: int
    comments: int
    charts_published: int
    likes_received: int
    comments_received: int


class SessionInfo(Schema):
    """A login session.

    Attributes:
        id: Session id.
        type: Game or website.
        created_at: Creation time.
        expires_at: Expiry time.
        current: Whether this request uses it.
    """

    id: UUID
    type: Literal["game", "website"]
    created_at: datetime
    expires_at: datetime
    current: bool


class NewSession(Schema):
    """A freshly created session token.

    Attributes:
        session: Bearer token.
        expires_at: Expiry time.
    """

    session: str
    expires_at: datetime


class LoginRequest(Schema):
    """A website login request.

    Attributes:
        id: Id to put in the Sonolus external login link.
        poll_secret: Secret required to collect the session; never put it in the link.
        expires_at: Time the link stops working.
    """

    id: str
    poll_secret: str
    expires_at: datetime


class ConnectionInfo(Schema):
    """A linked sign-in provider.

    Attributes:
        provider: Provider name.
        provider_user_id: Account id at the provider.
        display_name: Display name at the provider.
        linked_at: Link time.
    """

    provider: Literal["discord", "google"]
    provider_user_id: str
    display_name: str | None = None
    linked_at: datetime


class AuthorizationStart(Schema):
    """Where to send the user to approve a sign-in provider.

    Attributes:
        url: Provider authorization URL including state and PKCE challenge.
    """

    url: str


class ProviderCallback(Schema):
    """What the provider sent back to the website.

    Attributes:
        code: Authorization code.
        state: State value from the start call.
    """

    code: str = Field(min_length=1, max_length=2048)
    state: str = Field(min_length=1, max_length=4096)


class ScopeInfo(Schema):
    """An OAuth scope with its description.

    Attributes:
        scope: Scope name.
        description: What the scope allows.
        parent: Scope this one only works alongside, None for a top-level scope.
    """

    scope: str
    description: str
    parent: str | None = None


class OAuthAuthorization(Schema):
    """A third-party app the account authorized.

    Attributes:
        client_id: App client id.
        name: App name.
        description: App description.
        scopes: Granted scopes.
        authorized_at: First authorization time.
        last_used_at: Latest token issue time.
    """

    client_id: str
    name: str
    description: str | None = None
    scopes: list[ScopeInfo]
    authorized_at: datetime
    last_used_at: datetime


class Collaborator(Schema):
    """A chart collaborator.

    Attributes:
        account: Collaborator account.
        permissions: Chart permissions.
        added_at: Join time.
    """

    account: AccountSummary
    permissions: list[str]
    added_at: datetime


class CollaboratorInvite(Schema):
    """A pending collaboration invite.

    Attributes:
        id: Invite id.
        chart_id: Chart id.
        chart_title: Chart title.
        account_id: Invited account.
        permissions: Offered permissions.
        inviter: Inviting account, None when it's gone or was the admin key.
        jacket: Chart jacket URL.
        created_at: Invite time.
        expires_at: When the invite stops working.
    """

    id: UUID
    chart_id: str
    chart_title: str
    account_id: str
    permissions: list[str]
    inviter: AccountSummary | None = None
    jacket: str
    created_at: datetime
    expires_at: datetime


class OwnershipOffer(Schema):
    """A pending offer to take over a chart.

    Attributes:
        chart_id: Chart id.
        chart_title: Chart title.
        jacket: Chart jacket URL.
        owner: Owner offering the chart.
        account_id: Collaborator offered the chart.
        created_at: Offer time.
        expires_at: When the offer stops working.
    """

    chart_id: str
    chart_title: str
    jacket: str
    owner: AccountSummary
    account_id: str
    created_at: datetime
    expires_at: datetime


class CollaboratorList(Schema):
    """A chart's collaborators and pending invites.

    Attributes:
        collaborators: Current collaborators.
        invites: Pending invites.
    """

    collaborators: list[Collaborator]
    invites: list[CollaboratorInvite]


class PermissionGrant(Schema):
    """A staff permission held by an account.

    Attributes:
        permission: Permission name.
        granted_by: Granting account, None for the admin key or when a role includes it.
        granted_at: Grant time, None when a role includes it.
        included_by: The granted role that includes it, None when it was granted itself; such a
            permission can only go away with its role.
    """

    permission: str
    granted_by: str | None = None
    granted_at: datetime | None = None
    included_by: str | None = None


class PermissionInfo(Schema):
    """A staff permission accounts can hold.

    Attributes:
        permission: Permission name.
        description_key: Localization key of its description.
        role: Whether it's a role rather than a single permission.
        includes: Permissions it includes, empty for most single permissions.
    """

    permission: str
    description_key: str
    role: bool
    includes: list[str]


class ElevatedAccount(Schema):
    """An account holding staff permissions.

    Attributes:
        account: The account with its badges.
        permissions: Permissions it was granted, roles not expanded.
    """

    account: TaggedAccount
    permissions: list[str]


class StaffAction(Schema):
    """A logged staff action.

    Attributes:
        id: Log entry id.
        actor: Acting account, None for the admin key or a deleted account.
        via_admin_key: Whether the admin key performed it.
        action: Action name.
        target_type: Kind of target.
        target_id: Target id.
        previous_value: Value before.
        new_value: Value after.
        created_at: Time of the action.
    """

    id: int
    actor: AccountSummary | None = None
    via_admin_key: bool
    action: str
    target_type: str
    target_id: str
    previous_value: str | None = None
    new_value: str | None = None
    created_at: datetime


class ServedPromotion(Schema):
    """A promotion picked for the viewer.

    Attributes:
        chart: The promoted chart.
        view_code: Code to send when the viewer opens it.
    """

    chart: Chart
    view_code: str


class PromotionServe(Schema):
    """Result of asking for a promotion.

    Attributes:
        promotion: The promotion, or None when none is shown.
    """

    promotion: ServedPromotion | None = None


class SiteAssets(Schema):
    """Shared site images, served from storage.

    Attributes:
        banner: Server banner, also the default profile banner, as PNG.
        banner_webp: The same banner as WebP, smaller for the website.
        sonolus_banner: The banner cropped to a 6:1 strip for the Sonolus server, as PNG.
    """

    banner: FileRef | None = None
    banner_webp: FileRef | None = None
    sonolus_banner: FileRef | None = None


class Limits(Schema):
    """Upload limits.

    Attributes:
        files: Largest accepted upload per file kind, in bytes.
        text: Longest accepted text per field, plus ``tags_count``.
        rating: Rating bounds and decimal places.
        min_music_seconds: Shortest song accepted, in seconds.
    """

    files: dict[str, int]
    text: dict[str, int]
    rating: dict[str, int]
    min_music_seconds: float


class ResourceFile(Schema):
    """A resource file as Sonolus locates it.

    Attributes:
        hash: SHA-1 of the file.
        url: Where to download it.
    """

    hash: str
    url: str


class ResourceTag(Schema):
    """A Sonolus tag with display text, an icon, or both."""

    title: str | None = None
    icon: str | None = None


class Resource(Schema):
    """An engine, skin, particle or effect.

    Attributes:
        id: Stable identifier, independent of name and file version.
        kind: engine, skin, particle or effect.
        name: Sonolus item name, unique within the kind.
        official: Whether it is staff-managed and has no account owner.
        outdated: Whether its files were uploaded under an older Sonolus version than the current one.
        version: Sonolus item version its files were uploaded under.
        title: Title.
        subtitle: Subtitle.
        description: Description.
        author: The credit of an official one, the owner as ``username#handle`` otherwise.
        owner: Uploading account, None for official ones.
        thumbnail: Thumbnail image.
        files: The other files keyed by Sonolus item field, like data, texture or playData.
        settings: Kind-specific settings, only official ones have any set.
        tags: Sonolus titles and icons shown on the item.
        aliases: Previous Sonolus names for this item.
        created_at: When it was created.
        updated_at: When it last changed.
        is_own: Whether the caller owns it, only filled in on the details of one resource.
    """

    id: UUID
    kind: str
    name: str
    official: bool
    outdated: bool
    version: int
    title: str
    subtitle: str
    description: str
    author: str
    owner: AccountSummary | None
    thumbnail: ResourceFile
    files: dict[str, ResourceFile]
    settings: dict[str, Any]
    tags: list[ResourceTag] = []
    aliases: list[str] = []
    created_at: datetime
    updated_at: datetime
    is_own: bool = False


class ReportReasons(Schema):
    """Preset reasons each report target accepts; replays take an explanation instead.

    Attributes:
        chart: Reasons for reporting a chart.
        comment: Reasons for reporting a comment.
        resource: Reasons for reporting a community resource.
    """

    chart: list[str]
    comment: list[str]
    resource: list[str]


class Report(Schema):
    """A report of a chart, a comment or a replay, for staff.

    Attributes:
        id: Report id.
        target_type: chart, comment, replay or resource.
        chart: The chart, or the one the comment or replay is on; None when the caller can't see it
            and for resources.
        comment: The reported comment, None for other targets or once it is purged.
        record: The reported leaderboard record, None for other targets or once it is deleted.
        resource: The reported resource, None for other targets or once it is deleted.
        reporter: Reporting account, None once it is deleted.
        reason: Preset reason, None for replays.
        explanation: The reporter's own words.
        status: open, resolved or dismissed.
        resolver: Staff member who closed it, None while open, for the admin key or once deleted.
        note: Staff note left when closing it.
        resolved_at: When it was closed.
        created_at: When it was sent.
    """

    id: int
    target_type: Literal["chart", "comment", "replay", "resource"]
    chart: Chart | None = None
    comment: Comment | None = None
    record: LeaderboardRecord | None = None
    resource: Resource | None = None
    reporter: AccountSummary | None = None
    reason: str | None = None
    explanation: str | None = None
    status: Literal["open", "resolved", "dismissed"]
    resolver: AccountSummary | None = None
    note: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime


class SpotlightNomination(Schema):
    """A staff member's nomination for Spotlight, or for removal from it.

    Attributes:
        nominator: Nominating account.
        created_at: When it was nominated.
    """

    nominator: AccountSummary
    created_at: datetime


class ChartSpotlight(Schema):
    """A chart's Spotlight nominations, for staff.

    Attributes:
        needed: Nominations that make a chart a Spotlight Chart, or remove it.
        own: Whether the caller owns or collaborates on it, so may not nominate it.
        nominations: Nominations for Spotlight, oldest first.
        removal_nominations: Nominations for removal from Spotlight, oldest first.
        nominated: Whether the caller has nominated it for Spotlight.
        removal_nominated: Whether the caller has nominated it for removal from Spotlight.
    """

    needed: int
    own: bool
    nominations: list[SpotlightNomination]
    removal_nominations: list[SpotlightNomination]
    nominated: bool = False
    removal_nominated: bool = False


class NominatedChart(Schema):
    """A chart waiting for enough Spotlight nominations, or removal nominations.

    Attributes:
        chart: The chart.
        nominations: Nominations so far.
        needed: Nominations it takes.
        nominated: Whether the caller nominated it.
        own: Whether the caller owns or collaborates on it, so may not nominate it.
        latest: When it was last nominated.
    """

    chart: Chart
    nominations: int
    needed: int
    nominated: bool
    own: bool
    latest: datetime
