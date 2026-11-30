import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, field_validator

from app.database.core import Connection, fetch_all, fetch_one
from app.notifications import KIND_TEMPLATES, NotificationKind, Severity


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


async def read_all(
    connection: Connection,
    user_id: str,
    kind: NotificationKind | None = None,
    severity: Severity | None = None,
) -> None:
    """Mark an account's notifications read, optionally only one kind or severity.

    Args:
        connection: Database connection.
        user_id: Recipient account id.
        kind: Only this kind.
        severity: Only this severity.
    """
    where, args = _filters(kind, severity, True)
    await connection.execute(
        f"UPDATE notifications SET is_read = true WHERE user_id = $1{where}", user_id, *args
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
        UPDATE notifications SET is_read = true
        WHERE id = $1 AND user_id = $2
        RETURNING {COLUMNS}
        """,
        notification_id,
        user_id,
    )


async def set_read(
    connection: Connection, notification_id: int, user_id: str, is_read: bool
) -> NotificationRow | None:
    """Mark a notification read or unread.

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
        UPDATE notifications SET is_read = $3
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
