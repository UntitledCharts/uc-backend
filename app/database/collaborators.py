import json
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.database.core import Connection, fetch_all, fetch_one, fetch_value
from app.database.social import blocked_either_way


class CollaboratorRow(BaseModel):
    """A collaborator on a chart.

    Attributes:
        chart_id: Chart id.
        sonolus_id: Collaborator account id.
        sonolus_username: Collaborator display name.
        sonolus_handle: Collaborator handle.
        permissions: Chart permissions granted.
        added_by: Account that added the collaborator.
        added_at: Time they joined.
    """

    chart_id: str
    sonolus_id: str
    sonolus_username: str
    sonolus_handle: int
    permissions: list[str]
    added_by: str | None = None
    added_at: datetime


class InviteRow(BaseModel):
    """A pending collaboration invite.

    Attributes:
        id: Invite id.
        chart_id: Chart id.
        chart_title: Chart title.
        sonolus_id: Invited account id.
        permissions: Chart permissions offered.
        invited_by: Inviting account id.
        inviter_username: Inviting account's display name.
        inviter_handle: Inviting account's handle.
        storage_owner: Account the chart's files are stored under.
        jacket_file_hash: Chart jacket hash.
        created_at: Invite time.
        expires_at: When the invite stops working.
    """

    id: UUID
    chart_id: str
    chart_title: str
    sonolus_id: str
    permissions: list[str]
    invited_by: str | None = None
    inviter_username: str | None = None
    inviter_handle: int | None = None
    storage_owner: str
    jacket_file_hash: str
    created_at: datetime
    expires_at: datetime


def _invite_select(source: str, expiry: str) -> str:
    """Select invites with their chart and inviter.

    Args:
        source: Invite table or CTE, aliased i.
        expiry: Placeholder of the expiry days parameter.

    Returns:
        str: The query start, up to WHERE.
    """
    return f"""
        SELECT i.id, i.chart_id, c.title AS chart_title, i.sonolus_id, i.permissions, i.invited_by,
               ia.sonolus_username AS inviter_username, ia.sonolus_handle AS inviter_handle,
               c.storage_owner, c.jacket_file_hash, i.created_at,
               i.created_at + make_interval(days => {expiry}) AS expires_at
        FROM {source} i
        JOIN charts c ON c.id = i.chart_id
        LEFT JOIN accounts ia ON ia.sonolus_id = i.invited_by AND ia.deleted_at IS NULL
    """


async def get_collaborator(
    connection: Connection, chart_id: str, sonolus_id: str
) -> CollaboratorRow | None:
    """Fetch one collaborator of a chart.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        sonolus_id: Account id.

    Returns:
        CollaboratorRow | None: The collaborator, or None.
    """
    return await fetch_one(
        connection,
        CollaboratorRow,
        """
        SELECT cc.chart_id, cc.sonolus_id, a.sonolus_username, a.sonolus_handle, cc.permissions, cc.added_by, cc.added_at
        FROM chart_collaborators cc JOIN accounts a ON a.sonolus_id = cc.sonolus_id
        WHERE cc.chart_id = $1 AND cc.sonolus_id = $2
        """,
        chart_id,
        sonolus_id,
    )


async def collaborating_on(
    connection: Connection, sonolus_id: str, chart_ids: list[str]
) -> set[str]:
    """Find which of these charts an account collaborates on.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        chart_ids: Chart ids.

    Returns:
        set[str]: The chart ids it collaborates on.
    """
    records = await connection.fetch(
        "SELECT chart_id FROM chart_collaborators WHERE sonolus_id = $1 AND chart_id = ANY($2::text[])",
        sonolus_id,
        chart_ids,
    )
    return {record["chart_id"] for record in records}


async def list_collaborators(connection: Connection, chart_id: str) -> list[CollaboratorRow]:
    """List a chart's collaborators.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        list[CollaboratorRow]: The collaborators, oldest first.
    """
    return await fetch_all(
        connection,
        CollaboratorRow,
        """
        SELECT cc.chart_id, cc.sonolus_id, a.sonolus_username, a.sonolus_handle, cc.permissions, cc.added_by, cc.added_at
        FROM chart_collaborators cc JOIN accounts a ON a.sonolus_id = cc.sonolus_id
        WHERE cc.chart_id = $1
        ORDER BY cc.added_at
        """,
        chart_id,
    )


async def set_permissions(
    connection: Connection, chart_id: str, sonolus_id: str, permissions: list[str]
) -> bool:
    """Replace a collaborator's chart permissions.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        sonolus_id: Collaborator account id.
        permissions: New permissions.

    Returns:
        bool: Whether the collaborator exists.
    """
    updated = await connection.fetchval(
        "UPDATE chart_collaborators SET permissions = $3 WHERE chart_id = $1 AND sonolus_id = $2 RETURNING true",
        chart_id,
        sonolus_id,
        sorted(set(permissions)),
    )
    return bool(updated)


async def remove_collaborator(connection: Connection, chart_id: str, sonolus_id: str) -> bool:
    """Remove a collaborator.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        sonolus_id: Collaborator account id.

    Returns:
        bool: Whether a collaborator was removed.
    """
    deleted = await connection.fetchval(
        "DELETE FROM chart_collaborators WHERE chart_id = $1 AND sonolus_id = $2 RETURNING true",
        chart_id,
        sonolus_id,
    )
    return bool(deleted)


async def create_invite(
    connection: Connection,
    chart_id: str,
    sonolus_id: str,
    permissions: list[str],
    invited_by: str | None,
    expiry_days: int,
) -> tuple[UUID, bool, datetime]:
    """Invite an account, replacing any pending invite to the same chart.

    An expired invite counts as gone, so inviting again makes a new one.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.
        sonolus_id: Invited account id.
        permissions: Chart permissions offered.
        invited_by: Inviting account id.
        expiry_days: Days an invite works for.

    Returns:
        tuple[UUID, bool, datetime]: Invite id, whether the invite is new rather than a replaced
            one, and when it expires.
    """
    await connection.execute(
        """
        DELETE FROM chart_collaborator_invites
        WHERE chart_id = $1 AND sonolus_id = $2
            AND created_at <= CURRENT_TIMESTAMP - make_interval(days => $3)
        """,
        chart_id,
        sonolus_id,
        expiry_days,
    )
    record = await connection.fetchrow(
        """
        INSERT INTO chart_collaborator_invites (chart_id, sonolus_id, permissions, invited_by)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (chart_id, sonolus_id) DO UPDATE
        SET permissions = EXCLUDED.permissions, invited_by = EXCLUDED.invited_by, created_at = CURRENT_TIMESTAMP
        RETURNING id, (xmax = 0) AS created, created_at + make_interval(days => $5) AS expires_at
        """,
        chart_id,
        sonolus_id,
        sorted(set(permissions)),
        invited_by,
        expiry_days,
    )
    assert record is not None
    return record["id"], bool(record["created"]), record["expires_at"]


async def lock_chart_members(connection: Connection, chart_id: str) -> str | None:
    """Lock a chart's row against other member changes until the transaction ends.

    Rows that reference the chart can still be inserted meanwhile.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.

    Returns:
        str | None: The chart's owner, None when there is no such chart.
    """
    return await fetch_value(
        connection, "SELECT author FROM charts WHERE id = $1 FOR NO KEY UPDATE", chart_id
    )


async def count_members(
    connection: Connection, chart_id: str, expiry_days: int, excluding: str
) -> int:
    """Count a chart's collaborators and live invites, leaving one account out.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        expiry_days: Days an invite works for.
        excluding: Account whose collaboration or invite is left out.

    Returns:
        int: The count.
    """
    return int(
        await fetch_value(
            connection,
            """
            SELECT (
                SELECT COUNT(*) FROM chart_collaborators WHERE chart_id = $1 AND sonolus_id <> $3
            ) + (
                SELECT COUNT(*) FROM chart_collaborator_invites
                WHERE chart_id = $1 AND sonolus_id <> $3
                  AND created_at > CURRENT_TIMESTAMP - make_interval(days => $2)
            )
            """,
            chart_id,
            expiry_days,
            excluding,
        )
    )


async def list_invites_for_account(
    connection: Connection, sonolus_id: str, expiry_days: int
) -> list[InviteRow]:
    """List the invites an account received that haven't expired.

    Args:
        connection: Database connection.
        sonolus_id: Invited account id.
        expiry_days: Days an invite works for.

    Returns:
        list[InviteRow]: The invites, newest first.
    """
    return await fetch_all(
        connection,
        InviteRow,
        _invite_select("chart_collaborator_invites", "$2")
        + """
        WHERE i.sonolus_id = $1 AND c.deleted_at IS NULL AND i.created_at > CURRENT_TIMESTAMP - make_interval(days => $2)
        ORDER BY i.created_at DESC
        """,
        sonolus_id,
        expiry_days,
    )


async def list_invites_for_chart(
    connection: Connection, chart_id: str, expiry_days: int
) -> list[InviteRow]:
    """List a chart's pending invites that haven't expired.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        expiry_days: Days an invite works for.

    Returns:
        list[InviteRow]: The invites, newest first.
    """
    return await fetch_all(
        connection,
        InviteRow,
        _invite_select("chart_collaborator_invites", "$2")
        + """
        WHERE i.chart_id = $1 AND i.created_at > CURRENT_TIMESTAMP - make_interval(days => $2)
        ORDER BY i.created_at DESC
        """,
        chart_id,
        expiry_days,
    )


async def invite_chart(connection: Connection, invite_id: UUID) -> str | None:
    """Find which chart an invite is for, without locking it.

    Args:
        connection: Database connection.
        invite_id: Invite id.

    Returns:
        str | None: The chart id, or None when there is no such invite.
    """
    return await fetch_value(
        connection, "SELECT chart_id FROM chart_collaborator_invites WHERE id = $1", invite_id
    )


async def take_invite(
    connection: Connection, invite_id: UUID, sonolus_id: str, expiry_days: int
) -> InviteRow | None:
    """Delete an invite addressed to an account and return it, unless it had expired.

    Args:
        connection: Database connection.
        invite_id: Invite id.
        sonolus_id: Account the invite must be addressed to.
        expiry_days: Days an invite works for.

    Returns:
        InviteRow | None: The invite, or None when there was none or it had expired.
    """
    return await fetch_one(
        connection,
        InviteRow,
        """
        WITH taken AS (
            DELETE FROM chart_collaborator_invites WHERE id = $1 AND sonolus_id = $2 RETURNING *
        )
        """
        + _invite_select("taken", "$3")
        + """
        WHERE i.created_at > CURRENT_TIMESTAMP - make_interval(days => $3)
        """,
        invite_id,
        sonolus_id,
        expiry_days,
    )


async def cancel_invite(connection: Connection, chart_id: str, sonolus_id: str) -> bool:
    """Cancel a pending invite.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        sonolus_id: Invited account id.

    Returns:
        bool: Whether an invite was cancelled.
    """
    deleted = await connection.fetchval(
        "DELETE FROM chart_collaborator_invites WHERE chart_id = $1 AND sonolus_id = $2 RETURNING true",
        chart_id,
        sonolus_id,
    )
    return bool(deleted)


async def add_collaborator(
    connection: Connection,
    chart_id: str,
    sonolus_id: str,
    permissions: list[str],
    added_by: str | None,
) -> None:
    """Add a collaborator, leaving an existing collaborator and their permissions untouched.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        sonolus_id: Account id.
        permissions: Chart permissions.
        added_by: Account that invited them.
    """
    await connection.execute(
        """
        INSERT INTO chart_collaborators (chart_id, sonolus_id, permissions, added_by)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (chart_id, sonolus_id) DO NOTHING
        """,
        chart_id,
        sonolus_id,
        sorted(set(permissions)),
        added_by,
    )


async def invite_still_valid(connection: Connection, invite: InviteRow) -> bool:
    """Check under row locks that an invite's chart exists and its sender may still grant it.

    Args:
        connection: Database connection inside a transaction.
        invite: The invite.

    Returns:
        bool: True when the sender owns the chart, or still manages it, holds every permission
            offered and doesn't offer manage, and the invitee hasn't blocked or been blocked by
            the sender or the owner.
    """
    owner = await connection.fetchval(
        "SELECT author FROM charts WHERE id = $1 AND deleted_at IS NULL FOR SHARE",
        invite.chart_id,
    )
    if owner is None or invite.invited_by is None:
        return False
    for other in {owner, invite.invited_by}:
        if await blocked_either_way(connection, invite.sonolus_id, other):
            return False
    if invite.invited_by == owner:
        return True
    granted: list[str] | None = await connection.fetchval(
        """
        SELECT permissions FROM chart_collaborators
        WHERE chart_id = $1 AND sonolus_id = $2 FOR SHARE
        """,
        invite.chart_id,
        invite.invited_by,
    )
    if granted is None or "manage" not in granted or "manage" in invite.permissions:
        return False
    return set(invite.permissions) <= set(granted)


async def lock_account_charts(connection: Connection, sonolus_id: str) -> None:
    """Lock every chart an account collaborates on, in id order, before removing it from them.

    Args:
        connection: Database connection inside a transaction.
        sonolus_id: Account id.
    """
    await connection.execute(
        """
        SELECT 1 FROM charts
        WHERE id IN (SELECT chart_id FROM chart_collaborators WHERE sonolus_id = $1)
        ORDER BY id FOR NO KEY UPDATE
        """,
        sonolus_id,
    )


async def take_all_for_account(connection: Connection, sonolus_id: str) -> str | None:
    """Remove every collaboration and pending invite of an account.

    Args:
        connection: Database connection inside a transaction.
        sonolus_id: Account id.

    Returns:
        str | None: JSON snapshot of what was removed, for restoring it later, or None when the
            account had nothing.
    """
    await lock_account_charts(connection, sonolus_id)
    collaborations = await connection.fetch(
        """
        DELETE FROM chart_collaborators WHERE sonolus_id = $1
        RETURNING chart_id, permissions, added_by, added_at
        """,
        sonolus_id,
    )
    invites = await connection.fetch(
        """
        DELETE FROM chart_collaborator_invites WHERE sonolus_id = $1
        RETURNING chart_id, permissions, invited_by, created_at
        """,
        sonolus_id,
    )
    if not collaborations and not invites:
        return None
    return json.dumps(
        {
            "collaborations": [
                {
                    "chart_id": row["chart_id"],
                    "permissions": list(row["permissions"]),
                    "added_by": row["added_by"],
                    "added_at": row["added_at"].isoformat(),
                }
                for row in collaborations
            ],
            "invites": [
                {
                    "chart_id": row["chart_id"],
                    "permissions": list(row["permissions"]),
                    "invited_by": row["invited_by"],
                    "created_at": row["created_at"].isoformat(),
                }
                for row in invites
            ],
        }
    )


async def restore_for_account(connection: Connection, sonolus_id: str, snapshot: str) -> int:
    """Put back collaborations and invites removed by take_all_for_account.

    Charts that no longer exist are skipped, and nothing already present is overwritten. The
    collaborator limit doesn't apply: the account gets back the places it had.

    Args:
        connection: Database connection inside a transaction.
        sonolus_id: Account id.
        snapshot: JSON snapshot returned by take_all_for_account.

    Returns:
        int: Collaborations and invites restored.
    """
    data = json.loads(snapshot)
    await connection.execute(
        "SELECT 1 FROM charts WHERE id = ANY($1::text[]) ORDER BY id FOR NO KEY UPDATE",
        [item["chart_id"] for item in data.get("collaborations", [])],
    )
    restored = await connection.fetchval(
        """
        WITH added AS (
            INSERT INTO chart_collaborators (chart_id, sonolus_id, permissions, added_by, added_at)
            SELECT s.chart_id, $1, s.permissions, ab.sonolus_id, s.added_at
            FROM jsonb_to_recordset($2::jsonb)
                AS s(chart_id text, permissions text[], added_by text, added_at timestamptz)
            JOIN charts c ON c.id = s.chart_id AND c.author <> $1
            LEFT JOIN accounts ab ON ab.sonolus_id = s.added_by
            ON CONFLICT (chart_id, sonolus_id) DO NOTHING
            RETURNING 1
        )
        SELECT COUNT(*) FROM added
        """,
        sonolus_id,
        json.dumps(data.get("collaborations", [])),
    )
    invited = await connection.fetchval(
        """
        WITH added AS (
            INSERT INTO chart_collaborator_invites (chart_id, sonolus_id, permissions, invited_by, created_at)
            SELECT s.chart_id, $1, s.permissions, ib.sonolus_id, s.created_at
            FROM jsonb_to_recordset($2::jsonb)
                AS s(chart_id text, permissions text[], invited_by text, created_at timestamptz)
            JOIN charts c ON c.id = s.chart_id AND c.author <> $1
            LEFT JOIN accounts ib ON ib.sonolus_id = s.invited_by
            WHERE NOT EXISTS (
                SELECT 1 FROM chart_collaborators cc WHERE cc.chart_id = s.chart_id AND cc.sonolus_id = $1
            )
            ON CONFLICT (chart_id, sonolus_id) DO NOTHING
            RETURNING 1
        )
        SELECT COUNT(*) FROM added
        """,
        sonolus_id,
        json.dumps(data.get("invites", [])),
    )
    return int(restored or 0) + int(invited or 0)
