import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, field_validator

from app.database.core import Connection, fetch_all, fetch_one
from app.notifications import (
    GROUP_ACTORS_KEPT,
    GROUP_ACTORS_SHOWN,
    KIND_TEMPLATES,
    RETENTION_TEMPLATES,
    NotificationKind,
    Severity,
)


class NotificationRow(BaseModel):
    """A notification sent to an account.

    Attributes:
        id: Notification id.
        user_id: Recipient account id.
        template: Template key clients render, None for a custom notification.
        params: Values the template fills in.
        severity: How urgent it is.
        title: Custom title, None for a template notification.
        content: Custom body text.
        is_read: Whether the recipient read it.
        created_at: Sending time.
    """

    id: int
    user_id: str
    template: str | None = None
    params: dict[str, Any] = {}
    severity: Severity
    title: str | None = None
    content: str | None = None
    is_read: bool = False
    created_at: datetime

    @field_validator("params", mode="before")
    @classmethod
    def _decode_params(cls, value: object) -> object:
        """Decode the params column, which arrives as JSON text.

        Args:
            value: Stored value.

        Returns:
            object: The decoded object.
        """
        return json.loads(value) if isinstance(value, str) else value


COLUMNS = (
    "id, user_id, template, params, severity, title, content, "
    "COALESCE(is_read, false) AS is_read, created_at"
)


async def create_notification(
    connection: Connection,
    user_id: str,
    severity: Severity,
    *,
    template: str | None = None,
    params: dict[str, Any] | None = None,
    title: str | None = None,
    content: str | None = None,
) -> NotificationRow | None:
    """Send a notification, either from a template or with custom text.

    Args:
        connection: Database connection.
        user_id: Recipient account id.
        severity: How urgent it is.
        template: Template key clients render.
        params: Values the template fills in.
        title: Custom title.
        content: Custom body text.

    Returns:
        NotificationRow | None: The notification, or None when the recipient doesn't exist.
    """
    return await fetch_one(
        connection,
        NotificationRow,
        f"""
        INSERT INTO notifications (user_id, severity, template, params, title, content)
        SELECT $1, $2, $3, $4::jsonb, $5, $6
        WHERE EXISTS (SELECT 1 FROM accounts WHERE sonolus_id = $1)
        RETURNING {COLUMNS}
        """,
        user_id,
        severity,
        template,
        json.dumps(params or {}),
        title,
        content,
    )


def _merged_actors(key: str, limit: int) -> str:
    """Build SQL merging a grouped notification's actor list with the new event's, newest first.

    Args:
        key: Params key of the list.
        limit: Most entries kept.

    Returns:
        str: SQL expression of the merged JSON list.
    """
    return f"""(
        SELECT COALESCE(jsonb_agg(kept.x ORDER BY kept.o), '[]'::jsonb)
        FROM (
            SELECT merged.x, MIN(merged.o) AS o
            FROM (
                SELECT e.x, e.o FROM jsonb_array_elements(EXCLUDED.params -> '{key}') WITH ORDINALITY e(x, o)
                UNION ALL
                SELECT e.x, e.o + 1000000 FROM jsonb_array_elements(COALESCE(n.params -> '{key}', '[]'::jsonb)) WITH ORDINALITY e(x, o)
            ) merged
            GROUP BY merged.x
            ORDER BY MIN(merged.o)
            LIMIT {limit}
        ) kept
    )"""


GROUP_MERGE = f"""
    params = (n.params - 'actors' - 'actor_ids' - 'count')
        || (EXCLUDED.params - 'actors' - 'actor_ids' - 'count')
        || jsonb_build_object(
            'count', COALESCE((n.params ->> 'count')::integer, 1) + 1,
            'actors', {_merged_actors("actors", GROUP_ACTORS_SHOWN)},
            'actor_ids', {_merged_actors("actor_ids", GROUP_ACTORS_KEPT)}
        ),
    created_at = CURRENT_TIMESTAMP
"""


async def fan_out(
    connection: Connection,
    recipient_ids: list[str],
    template: str,
    severity: Severity,
    params: dict[str, Any],
    *,
    actor_id: str | None,
    optional: bool,
    group_key: str | None = None,
    mute_chart_id: str | None = None,
    blocked_actor_ids: list[str] | None = None,
    active_only: bool = False,
) -> int:
    """Send one template notification to many accounts in a single statement.

    Grouped notifications join the recipient's unread notification with the same group key,
    merging the newest actors into its params and counting the events.

    Args:
        connection: Database connection.
        recipient_ids: Accounts to notify; repeats and missing accounts are skipped.
        template: Template key clients render.
        severity: How urgent it is.
        params: Values the template fills in; grouped ones carry actors, actor_ids and count.
        actor_id: Who caused it, never notified, None for the admin key or a script.
        optional: Whether recipients may turn the template off in their settings.
        group_key: Key joining notifications into one while unread, None for no grouping.
        mute_chart_id: Chart whose per-chart mutes of the template apply, None for none.
        blocked_actor_ids: Accounts whose blockers are skipped, None to ignore blocks.
        active_only: Skip banned accounts and accounts pending deletion.

    Returns:
        int: Notifications created or updated.
    """
    if not recipient_ids:
        return 0
    conflict = (
        f"""
        ON CONFLICT (user_id, group_key) WHERE group_key IS NOT NULL AND is_read IS NOT TRUE
        DO UPDATE SET {GROUP_MERGE}
        """
        if group_key is not None
        else ""
    )
    active = "AND a.deleted_at IS NULL AND NOT COALESCE(a.banned, false)" if active_only else ""
    result = await connection.execute(
        f"""
        INSERT INTO notifications AS n (user_id, severity, template, params, group_key, created_at)
        SELECT r.id, $2, $3, $4::jsonb, $5, CURRENT_TIMESTAMP
        FROM (SELECT DISTINCT unnest($1::text[]) AS id) r
        JOIN accounts a ON a.sonolus_id = r.id {active}
        LEFT JOIN account_settings s ON s.sonolus_id = r.id
        WHERE r.id IS DISTINCT FROM $6
          AND (NOT $7 OR COALESCE((s.settings -> 'notifications' ->> $3)::boolean, true))
          AND ($8::text IS NULL OR NOT EXISTS (
              SELECT 1 FROM chart_notification_mutes m
              WHERE m.sonolus_id = r.id AND m.chart_id = $8 AND m.template = $3
          ))
          AND NOT EXISTS (
              SELECT 1 FROM account_blocks b
              WHERE b.blocker_id = r.id AND b.blocked_id = ANY ($9::text[])
          )
        {conflict}
        """,
        recipient_ids,
        severity,
        template,
        json.dumps(params),
        group_key,
        actor_id,
        optional,
        mute_chart_id,
        blocked_actor_ids or [],
    )
    return int(result.split()[-1])


async def fan_out_to_followers(
    connection: Connection,
    chart_id: str,
    template: str,
    severity: Severity,
    params: dict[str, Any],
) -> int:
    """Notify the bell-on followers of a chart's owner and credited collaborators, once each.

    Each notification also names the account its recipient follows, the owner first. The chart's
    members, followers who turned the template off, banned or leaving accounts, and followers who
    blocked the owner or the account they follow are skipped.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        template: Template key clients render.
        severity: How urgent it is.
        params: Values the template fills in.

    Returns:
        int: Notifications created.
    """
    result = await connection.execute(
        """
        WITH chart AS (
            SELECT id, author FROM charts WHERE id = $1
        ), credited AS (
            SELECT author AS id, 0 AS rank FROM chart
            UNION ALL
            SELECT cc.sonolus_id, 1 FROM chart_collaborators cc
            WHERE cc.chart_id = $1 AND 'credit' = ANY (cc.permissions)
        ), reached AS (
            SELECT DISTINCT ON (f.follower_id) f.follower_id, f.followee_id
            FROM account_follows f
            JOIN credited cr ON cr.id = f.followee_id
            WHERE f.notify
            ORDER BY f.follower_id, cr.rank, f.created_at
        )
        INSERT INTO notifications (user_id, severity, template, params, created_at)
        SELECT r.follower_id, $2, $3,
               $4::jsonb || jsonb_build_object(
                   'followed', fa.sonolus_username || '#' || fa.sonolus_handle,
                   'followed_id', fa.sonolus_id
               ),
               CURRENT_TIMESTAMP
        FROM reached r
        JOIN accounts a ON a.sonolus_id = r.follower_id
            AND a.deleted_at IS NULL AND NOT COALESCE(a.banned, false)
        JOIN accounts fa ON fa.sonolus_id = r.followee_id
        LEFT JOIN account_settings s ON s.sonolus_id = r.follower_id
        WHERE r.follower_id NOT IN (SELECT author FROM chart)
          AND NOT EXISTS (
              SELECT 1 FROM chart_collaborators m WHERE m.chart_id = $1 AND m.sonolus_id = r.follower_id
          )
          AND COALESCE((s.settings -> 'notifications' ->> $3)::boolean, true)
          AND NOT EXISTS (
              SELECT 1 FROM account_blocks b
              WHERE b.blocker_id = r.follower_id
                AND (b.blocked_id = r.followee_id OR b.blocked_id IN (SELECT author FROM chart))
          )
        """,
        chart_id,
        severity,
        template,
        json.dumps(params),
    )
    return int(result.split()[-1])


async def chart_mutes(connection: Connection, sonolus_id: str, chart_id: str) -> set[str]:
    """List the templates an account muted on a chart.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        chart_id: Chart id.

    Returns:
        set[str]: Muted templates.
    """
    records = await connection.fetch(
        "SELECT template FROM chart_notification_mutes WHERE sonolus_id = $1 AND chart_id = $2",
        sonolus_id,
        chart_id,
    )
    return {record["template"] for record in records}


async def set_chart_mutes(
    connection: Connection, sonolus_id: str, chart_id: str, changes: dict[str, bool]
) -> None:
    """Mute or unmute templates on a chart.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        chart_id: Chart id.
        changes: Template to whether it's sent.
    """
    muted = [template for template, sent in changes.items() if not sent]
    unmuted = [template for template, sent in changes.items() if sent]
    await connection.execute(
        """
        INSERT INTO chart_notification_mutes (sonolus_id, chart_id, template)
        SELECT $1, $2, unnest($3::text[])
        ON CONFLICT DO NOTHING
        """,
        sonolus_id,
        chart_id,
        muted,
    )
    await connection.execute(
        """
        DELETE FROM chart_notification_mutes
        WHERE sonolus_id = $1 AND chart_id = $2 AND template = ANY($3::text[])
        """,
        sonolus_id,
        chart_id,
        unmuted,
    )


async def delete_expired_social(
    connection: Connection, read_days: int, unread_days: int, limit: int
) -> int:
    """Delete one batch of social and comment notifications past their retention.

    Args:
        connection: Database connection.
        read_days: Days they are kept once read.
        unread_days: Days they are kept unread.
        limit: Most notifications deleted.

    Returns:
        int: Notifications deleted.
    """
    templates = ", ".join(f"'{template}'" for template in sorted(RETENTION_TEMPLATES))
    result = await connection.execute(
        f"""
        DELETE FROM notifications WHERE id IN (
            SELECT id FROM notifications
            WHERE template = ANY (ARRAY[{templates}])
              AND COALESCE(read_at, created_at) < CURRENT_TIMESTAMP - make_interval(days => $1)
              AND (is_read OR created_at < CURRENT_TIMESTAMP - make_interval(days => $2))
            LIMIT $3
        )
        """,
        read_days,
        unread_days,
        limit,
    )
    return int(result.split()[-1])


def _filters(
    kind: NotificationKind | None, severity: Severity | None, only_unread: bool
) -> tuple[str, list[object]]:
    """Build the conditions that follow ``user_id = $1``.

    Args:
        kind: Only this kind's templates, plus custom notifications for staff.
        severity: Only this severity.
        only_unread: Only unread notifications.

    Returns:
        tuple[str, list[object]]: The SQL, starting with AND, and its parameters from $2 on.
    """
    parts: list[str] = []
    args: list[object] = []
    if only_unread:
        parts.append("COALESCE(is_read, false) = false")
    if kind is not None:
        args.append(sorted(KIND_TEMPLATES[kind]))
        custom = "template IS NULL OR " if kind == "staff" else ""
        parts.append(f"({custom}template = ANY(${len(args) + 1}::text[]))")
    if severity is not None:
        args.append(severity)
        parts.append(f"severity = ${len(args) + 1}")
    return "".join(f" AND {part}" for part in parts), args


async def list_notifications(
    connection: Connection,
    user_id: str,
    offset: int,
    limit: int,
    only_unread: bool,
    kind: NotificationKind | None = None,
    severity: Severity | None = None,
) -> tuple[list[NotificationRow], int]:
    """List an account's notifications, newest first.

    Args:
        connection: Database connection.
        user_id: Recipient account id.
        offset: Notifications skipped.
        limit: Most notifications returned.
        only_unread: Only unread notifications.
        kind: Only this kind.
        severity: Only this severity.

    Returns:
        tuple[list[NotificationRow], int]: The page and the total number of matches.
    """
    where, args = _filters(kind, severity, only_unread)
    total = await connection.fetchval(
        f"SELECT COUNT(*) FROM notifications WHERE user_id = $1{where}", user_id, *args
    )
    rows = await fetch_all(
        connection,
        NotificationRow,
        f"""
        SELECT {COLUMNS} FROM notifications
        WHERE user_id = $1{where}
        ORDER BY created_at DESC, id DESC
        LIMIT ${len(args) + 2} OFFSET ${len(args) + 3}
        """,
        user_id,
        *args,
        limit,
        offset,
    )
    return rows, int(total or 0)


async def unread_counts(connection: Connection, user_id: str) -> tuple[int, int]:
    """Count an account's unread notifications, and the critical ones among them.

    Args:
        connection: Database connection.
        user_id: Recipient account id.

    Returns:
        tuple[int, int]: Unread notifications and unread critical notifications.
    """
    row = await connection.fetchrow(
        """
        SELECT COUNT(*) AS unread, COUNT(*) FILTER (WHERE severity = 'critical') AS critical
        FROM notifications WHERE user_id = $1 AND COALESCE(is_read, false) = false
        """,
        user_id,
    )
    return (int(row["unread"]), int(row["critical"])) if row else (0, 0)


async def mark_read(connection: Connection, user_id: str, ids: list[int]) -> None:
    """Mark some of an account's notifications read.

    Args:
        connection: Database connection.
        user_id: Recipient account id.
        ids: Notification ids, other accounts' ones are left alone.
    """
    await connection.execute(
        """
        UPDATE notifications SET is_read = true, read_at = CURRENT_TIMESTAMP
        WHERE user_id = $1 AND id = ANY($2::integer[]) AND NOT COALESCE(is_read, false)
        """,
        user_id,
        ids,
    )


async def get_notification(
    connection: Connection, notification_id: int, user_id: str
) -> NotificationRow | None:
    """Fetch a notification without changing its read state.

    Args:
        connection: Database connection.
        notification_id: Notification id.
        user_id: Recipient account id.

    Returns:
        NotificationRow | None: The notification, or None when not found for the account.
    """
    return await fetch_one(
        connection,
        NotificationRow,
        f"SELECT {COLUMNS} FROM notifications WHERE id = $1 AND user_id = $2",
        notification_id,
        user_id,
    )


async def read_notification(
    connection: Connection, notification_id: int, user_id: str
) -> NotificationRow | None:
    """Fetch a notification and mark it read.

    Args:
        connection: Database connection.
        notification_id: Notification id.
        user_id: Recipient account id.

    Returns:
        NotificationRow | None: The notification, or None when not found for the account.
    """
    return await fetch_one(
        connection,
        NotificationRow,
        f"""
        UPDATE notifications
        SET is_read = true, read_at = CASE WHEN is_read THEN read_at ELSE CURRENT_TIMESTAMP END
        WHERE id = $1 AND user_id = $2
        RETURNING {COLUMNS}
        """,
        notification_id,
        user_id,
    )


async def set_read(
    connection: Connection, notification_id: int, user_id: str, is_read: bool
) -> NotificationRow | None:
    """Mark a notification read or unread; marking it unread takes it out of its group.

    Args:
        connection: Database connection.
        notification_id: Notification id.
        user_id: Recipient account id.
        is_read: New read state.

    Returns:
        NotificationRow | None: The notification, or None when not found for the account.
    """
    return await fetch_one(
        connection,
        NotificationRow,
        f"""
        UPDATE notifications
        SET is_read = $3,
            read_at = CASE WHEN NOT $3 THEN NULL WHEN is_read THEN read_at ELSE CURRENT_TIMESTAMP END,
            group_key = CASE WHEN $3 THEN group_key END
        WHERE id = $1 AND user_id = $2
        RETURNING {COLUMNS}
        """,
        notification_id,
        user_id,
        is_read,
    )


async def delete_notification(connection: Connection, notification_id: int, user_id: str) -> bool:
    """Delete a notification.

    Args:
        connection: Database connection.
        notification_id: Notification id.
        user_id: Recipient account id.

    Returns:
        bool: Whether a notification was deleted.
    """
    deleted = await connection.fetchval(
        "DELETE FROM notifications WHERE id = $1 AND user_id = $2 RETURNING true",
        notification_id,
        user_id,
    )
    return bool(deleted)
