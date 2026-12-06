from datetime import datetime

from pydantic import BaseModel

from app.database.core import Connection, fetch_all, fetch_one


class CommentRow(BaseModel):
    """A comment on a chart.

    Attributes:
        id: Comment id.
        commenter: Commenting account id.
        commenter_username: Commenter's display name.
        commenter_handle: Commenter's handle.
        content: Comment text.
        created_at: Posting time.
        deleted_at: Deletion time, if deleted.
        chart_id: Chart id.
        reply_to_id: Comment this one replies to, None when it doesn't or that comment is gone.
    """

    id: int
    commenter: str | None = None
    commenter_username: str | None = None
    commenter_handle: int | None = None
    content: str
    created_at: datetime
    deleted_at: datetime | None = None
    chart_id: str | None = None
    reply_to_id: int | None = None


COMMENT_COLUMNS = """
    cm.id, cm.commenter, a.sonolus_username AS commenter_username, a.sonolus_handle AS commenter_handle,
    cm.content, cm.created_at, cm.deleted_at, cm.chart_id, cm.reply_to_id
"""


async def create_comment(
    connection: Connection,
    chart_id: str,
    commenter: str,
    content: str,
    reply_to_id: int | None = None,
) -> CommentRow | None:
    """Post a comment.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        commenter: Commenting account id.
        content: Comment text.
        reply_to_id: Comment of the same chart it replies to.

    Returns:
        CommentRow | None: The comment, or None when the chart doesn't exist.
    """
    return await fetch_one(
        connection,
        CommentRow,
        f"""
        WITH inserted AS (
            INSERT INTO comments (commenter, content, created_at, chart_id, reply_to_id)
            SELECT $2, $3, CURRENT_TIMESTAMP, $1, $4
            WHERE EXISTS (SELECT 1 FROM charts WHERE id = $1)
            RETURNING *
        )
        SELECT {COMMENT_COLUMNS} FROM inserted cm LEFT JOIN accounts a ON a.sonolus_id = cm.commenter
        """,
        chart_id,
        commenter,
        content,
        reply_to_id,
    )


async def get_comment(connection: Connection, chart_id: str, comment_id: int) -> CommentRow | None:
    """Fetch a comment of a chart.

    Args:
        connection: Database connection.
        chart_id: Chart id the comment must belong to.
        comment_id: Comment id.

    Returns:
        CommentRow | None: The comment, or None.
    """
    return await fetch_one(
        connection,
        CommentRow,
        f"""
        SELECT {COMMENT_COLUMNS} FROM comments cm LEFT JOIN accounts a ON a.sonolus_id = cm.commenter
        WHERE cm.id = $1 AND cm.chart_id = $2
        """,
        comment_id,
        chart_id,
    )


async def soft_delete_comment(connection: Connection, comment_id: int) -> bool:
    """Mark a comment deleted.

    Args:
        connection: Database connection.
        comment_id: Comment id.

    Returns:
        bool: Whether a live comment was deleted.
    """
    deleted = await connection.fetchval(
        """
        UPDATE comments SET deleted_at = CURRENT_TIMESTAMP
        WHERE id = $1 AND deleted_at IS NULL
        RETURNING true
        """,
        comment_id,
    )
    return bool(deleted)


async def list_comments(
    connection: Connection,
    chart_id: str,
    page: int,
    page_size: int,
    reply_to_id: int | None = None,
) -> tuple[list[CommentRow], int]:
    """List a chart's comments, newest first, including deleted ones.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        page: Zero-based page.
        page_size: Comments per page.
        reply_to_id: Only the replies to this comment.

    Returns:
        tuple[list[CommentRow], int]: The page and the total number of comments.
    """
    extra = [] if reply_to_id is None else [reply_to_id]
    total = await connection.fetchval(
        "SELECT COUNT(*) FROM comments cm WHERE cm.chart_id = $1"
        + ("" if reply_to_id is None else " AND cm.reply_to_id = $2"),
        chart_id,
        *extra,
    )
    replies = "" if reply_to_id is None else " AND cm.reply_to_id = $4"
    rows = await fetch_all(
        connection,
        CommentRow,
        f"""
        SELECT {COMMENT_COLUMNS} FROM comments cm LEFT JOIN accounts a ON a.sonolus_id = cm.commenter
        WHERE cm.chart_id = $1{replies}
        ORDER BY cm.created_at DESC, cm.id DESC
        LIMIT $2 OFFSET $3
        """,
        chart_id,
        page_size,
        page * page_size,
        *extra,
    )
    return rows, int(total or 0)


async def commented_before(
    connection: Connection, chart_id: str, commenter: str, comment_id: int
) -> bool:
    """Check whether an account commented on a chart before a comment.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        commenter: Account id.
        comment_id: The new comment, left out.

    Returns:
        bool: Whether it had commented already.
    """
    return bool(
        await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM comments WHERE chart_id = $1 AND commenter = $2 AND id <> $3)",
            chart_id,
            commenter,
            comment_id,
        )
    )


async def comment_position(connection: Connection, chart_id: str, comment_id: int) -> int | None:
    """Find where a comment sits in its chart's newest-first comment list.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        comment_id: Comment id.

    Returns:
        int | None: Zero-based position, or None when the chart has no such comment.
    """
    position = await connection.fetchval(
        """
        SELECT (
            SELECT COUNT(*) FROM comments newer
            WHERE newer.chart_id = $1 AND (newer.created_at, newer.id) > (target.created_at, target.id)
        )
        FROM comments target
        WHERE target.id = $2 AND target.chart_id = $1
        """,
        chart_id,
        comment_id,
    )
    return None if position is None else int(position)


async def reply_counts(connection: Connection, comment_ids: list[int]) -> dict[int, int]:
    """Count the replies to comments.

    Args:
        connection: Database connection.
        comment_ids: Comment ids.

    Returns:
        dict[int, int]: Reply counts keyed by comment id, comments without replies left out.
    """
    if not comment_ids:
        return {}
    records = await connection.fetch(
        """
        SELECT reply_to_id, COUNT(*) AS replies FROM comments
        WHERE reply_to_id = ANY($1::integer[])
        GROUP BY reply_to_id
        """,
        comment_ids,
    )
    return {record["reply_to_id"]: int(record["replies"]) for record in records}


async def get_comments(connection: Connection, comment_ids: list[int]) -> dict[int, CommentRow]:
    """Fetch comments by id.

    Args:
        connection: Database connection.
        comment_ids: Comment ids.

    Returns:
        dict[int, CommentRow]: Comments keyed by id.
    """
    if not comment_ids:
        return {}
    rows = await fetch_all(
        connection,
        CommentRow,
        f"""
        SELECT {COMMENT_COLUMNS} FROM comments cm LEFT JOIN accounts a ON a.sonolus_id = cm.commenter
        WHERE cm.id = ANY($1::integer[])
        """,
        list(set(comment_ids)),
    )
    return {row.id: row for row in rows}


async def list_account_comments(
    connection: Connection, account_id: str, page: int, page_size: int
) -> tuple[list[CommentRow], int]:
    """List an account's comments on every chart, newest first, including deleted ones.

    Args:
        connection: Database connection.
        account_id: Commenter's Sonolus id.
        page: Zero-based page.
        page_size: Comments per page.

    Returns:
        tuple[list[CommentRow], int]: The page and the total number of comments.
    """
    total = await connection.fetchval(
        "SELECT COUNT(*) FROM comments WHERE commenter = $1", account_id
    )
    rows = await fetch_all(
        connection,
        CommentRow,
        f"""
        SELECT {COMMENT_COLUMNS} FROM comments cm LEFT JOIN accounts a ON a.sonolus_id = cm.commenter
        WHERE cm.commenter = $1
        ORDER BY cm.created_at DESC, cm.id DESC
        LIMIT $2 OFFSET $3
        """,
        account_id,
        page_size,
        page * page_size,
    )
    return rows, int(total or 0)
