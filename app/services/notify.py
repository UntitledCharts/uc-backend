from datetime import datetime
from typing import Any

from app.database import notifications as notifications_db
from app.database.accounts import AccountRow
from app.database.charts import ChartRow
from app.database.comments import CommentRow
from app.database.core import Connection
from app.notifications import (
    CHART_TEMPLATES,
    OPTIONAL_TEMPLATES,
    TEMPLATE_SEVERITY,
    NotificationTemplate,
)
from app.services import chart_access


def account_label(account: AccountRow) -> str:
    """Name an account the way notifications show it.

    Args:
        account: The account.

    Returns:
        str: Text like ``name#1234``.
    """
    return f"{account.sonolus_username}#{account.sonolus_handle}"


def grouped_params(actor: AccountRow, params: dict[str, Any]) -> dict[str, Any]:
    """Add the actor fields grouped notifications merge.

    Args:
        actor: Who caused the event.
        params: The event's own values.

    Returns:
        dict[str, Any]: Params with actors, actor_ids and a count of one.
    """
    return {**params, "actors": [account_label(actor)], "actor_ids": [actor.sonolus_id], "count": 1}


async def send(
    connection: Connection,
    actor_id: str | None,
    recipient_id: str | None,
    template: NotificationTemplate,
    params: dict[str, Any],
) -> None:
    """Notify someone of something done to their account or content.

    Nothing is sent when they did it themselves, when they turned the template off in their
    notification settings, or when they muted it on the chart in params. Blocks don't apply.

    Args:
        connection: Database connection.
        actor_id: Who did it, None for the admin key or a script.
        recipient_id: Who to notify.
        template: Template key clients render.
        params: Values the template fills in.
    """
    if recipient_id is None:
        return
    await notifications_db.fan_out(
        connection,
        [recipient_id],
        template,
        TEMPLATE_SEVERITY[template],
        params,
        actor_id=actor_id,
        optional=template in OPTIONAL_TEMPLATES,
        mute_chart_id=params.get("chart_id") if template in CHART_TEMPLATES else None,
    )


async def new_comment(
    connection: Connection,
    chart: ChartRow,
    comment: CommentRow,
    commenter: AccountRow,
    replied: CommentRow | None,
) -> None:
    """Tell a chart's owner and credited collaborators about a comment, and its replied-to author.

    The replied-to author only gets the reply notification. Only accounts that can still read the
    chart are told. Both group while unread: one per chart, one per replied comment.

    Args:
        connection: Database connection.
        chart: The chart.
        comment: The new comment.
        commenter: Its author.
        replied: The comment it replies to, if any.
    """
    params = {
        "chart": chart.title,
        "chart_id": chart.id,
        "comment_id": comment.id,
        "comment": comment.content,
    }
    replied_author = (
        replied.commenter if replied is not None and replied.deleted_at is None else None
    )
    if replied_author is not None and not await chart_access.account_can_read(
        connection, chart, replied_author
    ):
        replied_author = None
    if replied is not None and replied_author is not None:
        await notifications_db.fan_out(
            connection,
            [replied_author],
            "comment_reply",
            TEMPLATE_SEVERITY["comment_reply"],
            grouped_params(commenter, {**params, "reply_to_id": replied.id}),
            actor_id=commenter.sonolus_id,
            optional=True,
            group_key=f"comment_reply:{replied.id}",
            mute_chart_id=chart.id,
            blocked_actor_ids=[commenter.sonolus_id],
            active_only=True,
        )
    recipients = [
        recipient
        for recipient in [chart.author, *(item.id for item in chart.credited)]
        if recipient != replied_author
        and await chart_access.account_can_read(connection, chart, recipient)
    ]
    await notifications_db.fan_out(
        connection,
        recipients,
        "chart_comment",
        TEMPLATE_SEVERITY["chart_comment"],
        grouped_params(commenter, params),
        actor_id=commenter.sonolus_id,
        optional=True,
        group_key=f"chart_comment:{chart.id}",
        mute_chart_id=chart.id,
        blocked_actor_ids=[commenter.sonolus_id],
        active_only=True,
    )


async def new_follower(connection: Connection, follower: AccountRow, followee_id: str) -> None:
    """Tell an account someone followed it, grouped while unread.

    Args:
        connection: Database connection.
        follower: The new follower.
        followee_id: Followed account id.
    """
    await notifications_db.fan_out(
        connection,
        [followee_id],
        "new_follower",
        TEMPLATE_SEVERITY["new_follower"],
        grouped_params(follower, {}),
        actor_id=follower.sonolus_id,
        optional=True,
        group_key="new_follower",
        blocked_actor_ids=[follower.sonolus_id],
        active_only=True,
    )


async def followed_release(
    connection: Connection, chart: ChartRow, publish_at: datetime | None
) -> None:
    """Tell followers with the bell on that a chart came out, or was scheduled to.

    Followers of the owner and of credited collaborators get one notification each; the chart's
    own members and followers who blocked the owner or the account they follow get none.

    Args:
        connection: Database connection.
        chart: The chart.
        publish_at: Scheduled publish time, None when the chart just went public.
    """
    template: NotificationTemplate = "followed_scheduled" if publish_at else "followed_published"
    params: dict[str, Any] = {
        "chart": chart.title,
        "chart_id": chart.id,
        "owner": f"{chart.author_username}#{chart.author_handle}",
        "owner_id": chart.author,
    }
    if publish_at is not None:
        params["publish_at"] = publish_at.isoformat()
    await notifications_db.fan_out_to_followers(
        connection, chart.id, template, TEMPLATE_SEVERITY[template], params
    )
