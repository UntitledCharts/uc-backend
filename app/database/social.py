from datetime import datetime

from pydantic import BaseModel

from app.database.core import Connection, fetch_all, fetch_one, fetch_value


class FollowRow(BaseModel):
    """One account following another.

    Attributes:
        follower_id: Following account id.
        followee_id: Followed account id.
        notify: Whether the follower is notified of the followee's new charts.
        created_at: Follow time.
    """

    follower_id: str
    followee_id: str
    notify: bool
    created_at: datetime


class BlockRow(BaseModel):
    """One account blocking another.

    Attributes:
        blocker_id: Blocking account id.
        blocked_id: Blocked account id.
        created_at: Block time.
    """

    blocker_id: str
    blocked_id: str
    created_at: datetime


async def lock_accounts(connection: Connection, account_ids: list[str]) -> None:
    """Lock accounts' rows in id order until the transaction ends.

    Follows, blocks, invites and ownership offers between them, and each account's limit checks,
    then run one at a time. Take it before locking any chart.

    Args:
        connection: Database connection inside a transaction.
        account_ids: Account ids.
    """
    await connection.execute(
        """
        SELECT 1 FROM accounts WHERE sonolus_id = ANY($1::text[])
        ORDER BY sonolus_id FOR NO KEY UPDATE
        """,
        account_ids,
    )


async def get_follow(
    connection: Connection, follower_id: str, followee_id: str
) -> FollowRow | None:
    """Fetch a follow.

    Args:
        connection: Database connection.
        follower_id: Following account id.
        followee_id: Followed account id.

    Returns:
        FollowRow | None: The follow, or None.
    """
    return await fetch_one(
        connection,
        FollowRow,
        """
        SELECT follower_id, followee_id, notify, created_at FROM account_follows
        WHERE follower_id = $1 AND followee_id = $2
        """,
        follower_id,
        followee_id,
    )


async def follow(connection: Connection, follower_id: str, followee_id: str, notify: bool) -> bool:
    """Follow an account, or change the bell of an existing follow.

    Args:
        connection: Database connection.
        follower_id: Following account id.
        followee_id: Followed account id.
        notify: Whether to be notified of the followee's new charts.

    Returns:
        bool: Whether the follow is new.
    """
    created = await fetch_value(
        connection,
        """
        INSERT INTO account_follows (follower_id, followee_id, notify) VALUES ($1, $2, $3)
        ON CONFLICT (follower_id, followee_id) DO UPDATE SET notify = EXCLUDED.notify
        RETURNING (xmax = 0)
        """,
        follower_id,
        followee_id,
        notify,
    )
    return bool(created)


async def set_follow_notify(
    connection: Connection, follower_id: str, followee_id: str, notify: bool
) -> bool:
    """Turn an existing follow's bell on or off.

    Args:
        connection: Database connection.
        follower_id: Following account id.
        followee_id: Followed account id.
        notify: Whether to be notified of the followee's new charts.

    Returns:
        bool: Whether the follow exists.
    """
    updated = await fetch_value(
        connection,
        """
        UPDATE account_follows SET notify = $3
        WHERE follower_id = $1 AND followee_id = $2
        RETURNING true
        """,
        follower_id,
        followee_id,
        notify,
    )
    return bool(updated)


async def unfollow(connection: Connection, follower_id: str, followee_id: str) -> bool:
    """Stop following an account.

    Args:
        connection: Database connection.
        follower_id: Following account id.
        followee_id: Followed account id.

    Returns:
        bool: Whether a follow was removed.
    """
    deleted = await fetch_value(
        connection,
        "DELETE FROM account_follows WHERE follower_id = $1 AND followee_id = $2 RETURNING true",
        follower_id,
        followee_id,
    )
    return bool(deleted)


async def claim_follow_notice(connection: Connection, follower_id: str, followee_id: str) -> bool:
    """Record that a follow was announced, once per pair of accounts ever.

    Args:
        connection: Database connection.
        follower_id: Following account id.
        followee_id: Followed account id.

    Returns:
        bool: Whether this is the pair's first follow, so it should be announced.
    """
    claimed = await fetch_value(
        connection,
        """
        INSERT INTO account_follow_notices (follower_id, followee_id) VALUES ($1, $2)
        ON CONFLICT DO NOTHING
        RETURNING true
        """,
        follower_id,
        followee_id,
    )
    return bool(claimed)


async def following_count(connection: Connection, follower_id: str) -> int:
    """Count the accounts an account follows.

    Args:
        connection: Database connection.
        follower_id: Following account id.

    Returns:
        int: The count.
    """
    return int(
        await fetch_value(
            connection, "SELECT COUNT(*) FROM account_follows WHERE follower_id = $1", follower_id
        )
    )


async def followee_ids(connection: Connection, follower_id: str) -> list[str]:
    """List the accounts an account follows.

    Args:
        connection: Database connection.
        follower_id: Following account id.

    Returns:
        list[str]: Account ids.
    """
    records = await connection.fetch(
        "SELECT followee_id FROM account_follows WHERE follower_id = $1", follower_id
    )
    return [record["followee_id"] for record in records]


async def list_followers(
    connection: Connection, followee_id: str, page: int, page_size: int
) -> tuple[list[FollowRow], int]:
    """List an account's followers, newest first, skipping accounts pending deletion.

    Args:
        connection: Database connection.
        followee_id: Followed account id.
        page: Zero-based page.
        page_size: Follows per page.

    Returns:
        tuple[list[FollowRow], int]: The page and the total.
    """
    total = await fetch_value(
        connection,
        """
        SELECT a.follower_count - (
            SELECT COUNT(*) FROM accounts d
            JOIN account_follows f ON f.follower_id = d.sonolus_id AND f.followee_id = $1
            WHERE d.deleted_at IS NOT NULL
        )
        FROM accounts a WHERE a.sonolus_id = $1
        """,
        followee_id,
    )
    rows = await fetch_all(
        connection,
        FollowRow,
        """
        SELECT f.follower_id, f.followee_id, f.notify, f.created_at
        FROM account_follows f
        WHERE f.followee_id = $1
          AND f.follower_id NOT IN (SELECT sonolus_id FROM accounts WHERE deleted_at IS NOT NULL)
        ORDER BY f.created_at DESC, f.follower_id
        LIMIT $2 OFFSET $3
        """,
        followee_id,
        page_size,
        page * page_size,
    )
    return rows, int(total)


async def list_following(
    connection: Connection, follower_id: str, page: int, page_size: int
) -> tuple[list[FollowRow], int]:
    """List the accounts an account follows, newest first, skipping accounts pending deletion.

    Args:
        connection: Database connection.
        follower_id: Following account id.
        page: Zero-based page.
        page_size: Follows per page.

    Returns:
        tuple[list[FollowRow], int]: The page and the total.
    """
    total = await fetch_value(
        connection,
        """
        SELECT a.following_count - (
            SELECT COUNT(*) FROM accounts d
            JOIN account_follows f ON f.followee_id = d.sonolus_id AND f.follower_id = $1
            WHERE d.deleted_at IS NOT NULL
        )
        FROM accounts a WHERE a.sonolus_id = $1
        """,
        follower_id,
    )
    rows = await fetch_all(
        connection,
        FollowRow,
        """
        SELECT f.follower_id, f.followee_id, f.notify, f.created_at
        FROM account_follows f
        WHERE f.follower_id = $1
          AND f.followee_id NOT IN (SELECT sonolus_id FROM accounts WHERE deleted_at IS NOT NULL)
        ORDER BY f.created_at DESC, f.followee_id
        LIMIT $2 OFFSET $3
        """,
        follower_id,
        page_size,
        page * page_size,
    )
    return rows, int(total)


async def is_blocked(connection: Connection, blocker_id: str, blocked_id: str) -> bool:
    """Check whether one account blocked another.

    Args:
        connection: Database connection.
        blocker_id: Possibly blocking account id.
        blocked_id: Possibly blocked account id.

    Returns:
        bool: Whether the block exists.
    """
    return bool(
        await fetch_value(
            connection,
            "SELECT true FROM account_blocks WHERE blocker_id = $1 AND blocked_id = $2",
            blocker_id,
            blocked_id,
        )
    )


async def blocked_either_way(connection: Connection, first_id: str, second_id: str) -> bool:
    """Check whether either of two accounts blocked the other.

    Args:
        connection: Database connection.
        first_id: One account id.
        second_id: The other account id.

    Returns:
        bool: Whether a block exists in either direction.
    """
    return bool(
        await fetch_value(
            connection,
            """
            SELECT true FROM account_blocks
            WHERE (blocker_id = $1 AND blocked_id = $2) OR (blocker_id = $2 AND blocked_id = $1)
            LIMIT 1
            """,
            first_id,
            second_id,
        )
    )


async def blocked_ids(connection: Connection, blocker_id: str | None) -> list[str]:
    """List the accounts an account blocked.

    Args:
        connection: Database connection.
        blocker_id: Blocking account id, None for a logged-out viewer.

    Returns:
        list[str]: Account ids, empty for a logged-out viewer.
    """
    if blocker_id is None:
        return []
    records = await connection.fetch(
        "SELECT blocked_id FROM account_blocks WHERE blocker_id = $1", blocker_id
    )
    return [record["blocked_id"] for record in records]


async def block_count(connection: Connection, blocker_id: str) -> int:
    """Count the accounts an account blocked.

    Args:
        connection: Database connection.
        blocker_id: Blocking account id.

    Returns:
        int: The count.
    """
    return int(
        await fetch_value(
            connection, "SELECT COUNT(*) FROM account_blocks WHERE blocker_id = $1", blocker_id
        )
    )


async def block(connection: Connection, blocker_id: str, blocked_id: str) -> bool:
    """Block an account, ending follows, invites and ownership offers between the two.

    Collaborations already in place stay.

    Args:
        connection: Database connection inside a transaction.
        blocker_id: Blocking account id.
        blocked_id: Blocked account id.

    Returns:
        bool: Whether the block is new.
    """
    created = await fetch_value(
        connection,
        """
        INSERT INTO account_blocks (blocker_id, blocked_id) VALUES ($1, $2)
        ON CONFLICT DO NOTHING
        RETURNING true
        """,
        blocker_id,
        blocked_id,
    )
    await connection.execute(
        """
        DELETE FROM account_follows
        WHERE (follower_id = $1 AND followee_id = $2) OR (follower_id = $2 AND followee_id = $1)
        """,
        blocker_id,
        blocked_id,
    )
    await connection.execute(
        """
        DELETE FROM chart_collaborator_invites i
        USING charts c
        WHERE c.id = i.chart_id
          AND ((i.sonolus_id = $2 AND (c.author = $1 OR i.invited_by = $1))
            OR (i.sonolus_id = $1 AND (c.author = $2 OR i.invited_by = $2)))
        """,
        blocker_id,
        blocked_id,
    )
    await connection.execute(
        """
        DELETE FROM chart_ownership_offers
        WHERE (from_id = $1 AND to_id = $2) OR (from_id = $2 AND to_id = $1)
        """,
        blocker_id,
        blocked_id,
    )
    return bool(created)


async def unblock(connection: Connection, blocker_id: str, blocked_id: str) -> bool:
    """Remove a block.

    Args:
        connection: Database connection.
        blocker_id: Blocking account id.
        blocked_id: Blocked account id.

    Returns:
        bool: Whether a block was removed.
    """
    deleted = await fetch_value(
        connection,
        "DELETE FROM account_blocks WHERE blocker_id = $1 AND blocked_id = $2 RETURNING true",
        blocker_id,
        blocked_id,
    )
    return bool(deleted)


async def list_blocks(
    connection: Connection, blocker_id: str, page: int, page_size: int
) -> tuple[list[BlockRow], int]:
    """List the accounts an account blocked, newest first.

    Args:
        connection: Database connection.
        blocker_id: Blocking account id.
        page: Zero-based page.
        page_size: Blocks per page.

    Returns:
        tuple[list[BlockRow], int]: The page and the total.
    """
    total = await fetch_value(
        connection, "SELECT COUNT(*) FROM account_blocks WHERE blocker_id = $1", blocker_id
    )
    rows = await fetch_all(
        connection,
        BlockRow,
        """
        SELECT blocker_id, blocked_id, created_at FROM account_blocks
        WHERE blocker_id = $1
        ORDER BY created_at DESC, blocked_id
        LIMIT $2 OFFSET $3
        """,
        blocker_id,
        page_size,
        page * page_size,
    )
    return rows, int(total)
