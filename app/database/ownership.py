from datetime import datetime

from pydantic import BaseModel

from app.auth.catalog import ALL_CHART_PERMISSIONS
from app.database.core import Connection, fetch_all, fetch_one, fetch_value


class OfferRow(BaseModel):
    """A pending offer to take over a chart.

    Attributes:
        chart_id: Chart id.
        chart_title: Chart title.
        storage_owner: Account the chart's files are stored under.
        jacket_file_hash: Jacket file hash.
        from_id: Offering owner's account id.
        from_username: Offering owner's display name.
        from_handle: Offering owner's handle.
        to_id: Account offered the chart.
        created_at: Offer time.
        expires_at: When the offer stops working.
    """

    chart_id: str
    chart_title: str
    storage_owner: str
    jacket_file_hash: str
    from_id: str
    from_username: str
    from_handle: int
    to_id: str
    created_at: datetime
    expires_at: datetime


OFFER_COLUMNS = """
    o.chart_id, c.title AS chart_title, c.storage_owner, c.jacket_file_hash,
    o.from_id, fa.sonolus_username AS from_username, fa.sonolus_handle AS from_handle,
    o.to_id, o.created_at, o.created_at + make_interval(days => $EXPIRY) AS expires_at
"""


def _columns(expiry_placeholder: str) -> str:
    """Offer columns with the expiry parameter filled in.

    Args:
        expiry_placeholder: Placeholder of the expiry days parameter.

    Returns:
        str: Select list.
    """
    return OFFER_COLUMNS.replace("$EXPIRY", expiry_placeholder)


async def create_offer(
    connection: Connection, chart_id: str, from_id: str, to_id: str, expiry_days: int
) -> OfferRow:
    """Offer a chart to an account, replacing the chart's earlier offer.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        from_id: Owner making the offer.
        to_id: Account offered the chart.
        expiry_days: Days an offer works for.

    Returns:
        OfferRow: The offer.
    """
    await connection.execute(
        """
        INSERT INTO chart_ownership_offers (chart_id, from_id, to_id) VALUES ($1, $2, $3)
        ON CONFLICT (chart_id) DO UPDATE
        SET from_id = EXCLUDED.from_id, to_id = EXCLUDED.to_id, created_at = CURRENT_TIMESTAMP
        """,
        chart_id,
        from_id,
        to_id,
    )
    offer = await get_offer(connection, chart_id, expiry_days)
    assert offer is not None
    return offer


async def get_offer(connection: Connection, chart_id: str, expiry_days: int) -> OfferRow | None:
    """Fetch a chart's offer that hasn't expired.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        expiry_days: Days an offer works for.

    Returns:
        OfferRow | None: The offer, or None.
    """
    return await fetch_one(
        connection,
        OfferRow,
        f"""
        SELECT {_columns("$2")}
        FROM chart_ownership_offers o
        JOIN charts c ON c.id = o.chart_id
        JOIN accounts fa ON fa.sonolus_id = o.from_id
        WHERE o.chart_id = $1 AND o.created_at > CURRENT_TIMESTAMP - make_interval(days => $2)
        """,
        chart_id,
        expiry_days,
    )


async def list_offers_for_account(
    connection: Connection, to_id: str, expiry_days: int
) -> list[OfferRow]:
    """List live offers made to an account, newest first.

    Args:
        connection: Database connection.
        to_id: Account offered the charts.
        expiry_days: Days an offer works for.

    Returns:
        list[OfferRow]: The offers.
    """
    return await fetch_all(
        connection,
        OfferRow,
        f"""
        SELECT {_columns("$2")}
        FROM chart_ownership_offers o
        JOIN charts c ON c.id = o.chart_id
        JOIN accounts fa ON fa.sonolus_id = o.from_id
        WHERE o.to_id = $1 AND c.deleted_at IS NULL
          AND o.created_at > CURRENT_TIMESTAMP - make_interval(days => $2)
        ORDER BY o.created_at DESC
        """,
        to_id,
        expiry_days,
    )


async def cancel_offer(connection: Connection, chart_id: str, from_id: str) -> bool:
    """Withdraw a chart's offer made by an account.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        from_id: Account that made the offer.

    Returns:
        bool: Whether an offer was withdrawn.
    """
    deleted = await fetch_value(
        connection,
        "DELETE FROM chart_ownership_offers WHERE chart_id = $1 AND from_id = $2 RETURNING true",
        chart_id,
        from_id,
    )
    return bool(deleted)


async def take_offer(
    connection: Connection, chart_id: str, to_id: str, expiry_days: int
) -> OfferRow | None:
    """Remove a chart's live offer made to an account and return it, in one step.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        to_id: Account the offer must be made to.
        expiry_days: Days an offer works for.

    Returns:
        OfferRow | None: The offer, or None when there was no live one.
    """
    return await fetch_one(
        connection,
        OfferRow,
        f"""
        WITH taken AS (
            DELETE FROM chart_ownership_offers
            WHERE chart_id = $1 AND to_id = $3
              AND created_at > CURRENT_TIMESTAMP - make_interval(days => $2)
            RETURNING chart_id, from_id, to_id, created_at
        )
        SELECT {_columns("$2")}
        FROM taken o
        JOIN charts c ON c.id = o.chart_id
        JOIN accounts fa ON fa.sonolus_id = o.from_id
        """,
        chart_id,
        expiry_days,
        to_id,
    )


async def drop_offers_between(connection: Connection, chart_id: str, account_id: str) -> None:
    """Withdraw a chart's offer made to an account, when it stops collaborating on the chart.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        account_id: Account offered the chart.
    """
    await connection.execute(
        "DELETE FROM chart_ownership_offers WHERE chart_id = $1 AND to_id = $2",
        chart_id,
        account_id,
    )


async def transfer(connection: Connection, chart_id: str, from_id: str, to_id: str) -> bool:
    """Hand a chart to one of its collaborators, keeping the old owner as a full collaborator.

    The chart's files stay under the uploader's storage prefix. Pending invites to accounts the new
    owner blocked, or that blocked them, are dropped.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.
        from_id: Current owner.
        to_id: Collaborator taking the chart over.

    Returns:
        bool: Whether the chart changed hands; False when the owner changed meanwhile, the chart
            was deleted or the new owner no longer collaborates on it.
    """
    owner = await fetch_value(
        connection,
        "SELECT author FROM charts WHERE id = $1 AND deleted_at IS NULL FOR NO KEY UPDATE",
        chart_id,
    )
    if owner != from_id:
        return False
    left = await fetch_value(
        connection,
        "DELETE FROM chart_collaborators WHERE chart_id = $1 AND sonolus_id = $2 RETURNING true",
        chart_id,
        to_id,
    )
    if not left:
        return False
    await connection.execute(
        "UPDATE charts SET author = $2, updated_at = CURRENT_TIMESTAMP WHERE id = $1",
        chart_id,
        to_id,
    )
    await connection.execute(
        """
        INSERT INTO chart_collaborators (chart_id, sonolus_id, permissions, added_by)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (chart_id, sonolus_id) DO UPDATE SET permissions = EXCLUDED.permissions
        """,
        chart_id,
        from_id,
        sorted(ALL_CHART_PERMISSIONS),
        to_id,
    )
    await connection.execute(
        """
        DELETE FROM chart_collaborator_invites i
        WHERE i.chart_id = $1
          AND (i.sonolus_id = $2 OR EXISTS (
              SELECT 1 FROM account_blocks b
              WHERE (b.blocker_id = $3 AND b.blocked_id = i.sonolus_id)
                 OR (b.blocker_id = i.sonolus_id AND b.blocked_id = $3)
          ))
        """,
        chart_id,
        from_id,
        to_id,
    )
    return True
