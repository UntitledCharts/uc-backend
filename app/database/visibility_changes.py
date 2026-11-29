from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.database.core import Connection, fetch_all

ChangeKind = Literal["status", "schedule", "scheduled_publish"]


class VisibilityChangeRow(BaseModel):
    """One change to a chart's visibility or scheduled publish.

    Attributes:
        revision: The chart's revision when it changed.
        kind: ``status`` for a visibility change, ``schedule`` for a scheduled publish set, moved
            or cancelled, ``scheduled_publish`` when the schedule made the chart public.
        previous_status: Visibility before a status change.
        status: Visibility after a status change.
        previous_publish_at: Scheduled publish time before a schedule change.
        publish_at: Scheduled publish time after a schedule change, None when cancelled.
        actor_id: Account that made the change, None for the admin key, the schedule or a
            deleted account.
        actor_handle: Handle of that account.
        actor_username: Username of that account.
        via_admin_key: Whether the admin key made it.
        by_staff: Whether staff made it through staff power.
        notice: Moderator notice written with the change, None without one.
        created_at: When it happened.
    """

    revision: int
    kind: ChangeKind
    previous_status: str | None
    status: str | None
    previous_publish_at: datetime | None
    publish_at: datetime | None
    actor_id: str | None
    actor_handle: int | None
    actor_username: str | None
    via_admin_key: bool
    by_staff: bool
    notice: str | None
    created_at: datetime


async def record_status_change(
    connection: Connection,
    chart_id: str,
    previous_status: str,
    status: str,
    actor_id: str | None,
    via_admin_key: bool,
    by_staff: bool,
    notice: str | None,
) -> None:
    """Record a visibility change at the chart's current revision.

    Args:
        connection: Database connection, ideally the transaction making the change.
        chart_id: Chart id.
        previous_status: Visibility before.
        status: Visibility after.
        actor_id: Account that made it, None for the admin key.
        via_admin_key: Whether the admin key made it.
        by_staff: Whether staff made it through staff power.
        notice: Moderator notice written with it, None without one.
    """
    await connection.execute(
        """
        INSERT INTO chart_visibility_changes
            (chart_id, revision, kind, previous_status, status, actor_id, via_admin_key, by_staff, notice)
        SELECT id, revision, 'status', $2, $3, $4, $5, $6, $7 FROM charts WHERE id = $1
        """,
        chart_id,
        previous_status,
        status,
        actor_id,
        via_admin_key,
        by_staff,
        notice,
    )


async def record_schedule_change(
    connection: Connection,
    chart_id: str,
    previous_publish_at: datetime | None,
    publish_at: datetime | None,
    actor_id: str | None,
    via_admin_key: bool,
    by_staff: bool,
) -> None:
    """Record a scheduled publish being set, moved or cancelled at the chart's current revision.

    Args:
        connection: Database connection, ideally the transaction making the change.
        chart_id: Chart id.
        previous_publish_at: Scheduled time before, None when there was none.
        publish_at: Scheduled time after, None when cancelled.
        actor_id: Account that made it, None for the admin key.
        via_admin_key: Whether the admin key made it.
        by_staff: Whether staff made it through staff power.
    """
    await connection.execute(
        """
        INSERT INTO chart_visibility_changes
            (chart_id, revision, kind, previous_publish_at, publish_at, actor_id, via_admin_key, by_staff)
        SELECT id, revision, 'schedule', $2, $3, $4, $5, $6 FROM charts WHERE id = $1
        """,
        chart_id,
        previous_publish_at,
        publish_at,
        actor_id,
        via_admin_key,
        by_staff,
    )


async def record_scheduled_publishes(
    connection: Connection, published: list[tuple[str, str, datetime | None]]
) -> None:
    """Record charts the schedule made public.

    Args:
        connection: Database connection inside the transaction that published them.
        published: Chart id, visibility before and the scheduled time of each chart.
    """
    if not published:
        return
    await connection.executemany(
        """
        INSERT INTO chart_visibility_changes
            (chart_id, revision, kind, previous_status, status, previous_publish_at)
        SELECT id, revision, 'scheduled_publish', $2, 'PUBLIC', $3 FROM charts WHERE id = $1
        """,
        published,
    )


async def list_changes(connection: Connection, chart_id: str) -> list[VisibilityChangeRow]:
    """List a chart's visibility and schedule changes, oldest first.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        list[VisibilityChangeRow]: The changes.
    """
    return await fetch_all(
        connection,
        VisibilityChangeRow,
        """
        SELECT v.revision, v.kind, v.previous_status, v.status, v.previous_publish_at,
            v.publish_at, v.actor_id, a.sonolus_handle AS actor_handle,
            a.sonolus_username AS actor_username, v.via_admin_key, v.by_staff, v.notice,
            v.created_at
        FROM chart_visibility_changes v
        LEFT JOIN accounts a ON a.sonolus_id = v.actor_id
        WHERE v.chart_id = $1
        ORDER BY v.created_at, v.id
        """,
        chart_id,
    )
