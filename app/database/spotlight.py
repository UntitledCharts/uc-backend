from datetime import datetime

from pydantic import BaseModel

from app.database.core import Connection, fetch_all, fetch_value


class NominationRow(BaseModel):
    """A staff member's nomination of a chart for Spotlight, or for removal from it.

    Attributes:
        nominator_id: Nominating account.
        nominator_username: Nominator's Sonolus username.
        nominator_handle: Nominator's Sonolus handle.
        created_at: When it was nominated.
    """

    nominator_id: str
    nominator_username: str
    nominator_handle: int
    created_at: datetime


class NominatedChartRow(BaseModel):
    """A chart waiting for enough nominations.

    Attributes:
        chart_id: Chart id.
        nominations: Nominations so far.
        latest: When it was last nominated.
    """

    chart_id: str
    nominations: int
    latest: datetime


async def add_nomination(
    connection: Connection, chart_id: str, nominator_id: str, removal: bool
) -> bool:
    """Nominate a chart for Spotlight, or a Spotlight Chart for removal.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        nominator_id: Nominating account.
        removal: Whether it's a removal nomination.

    Returns:
        bool: False when this account had already nominated it.
    """
    value = await fetch_value(
        connection,
        """
        INSERT INTO spotlight_nominations (chart_id, nominator_id, removal) VALUES ($1, $2, $3)
        ON CONFLICT DO NOTHING RETURNING chart_id
        """,
        chart_id,
        nominator_id,
        removal,
    )
    return value is not None


async def remove_nomination(
    connection: Connection, chart_id: str, nominator_id: str, removal: bool
) -> bool:
    """Withdraw a nomination.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        nominator_id: Nominating account.
        removal: Whether it's a removal nomination.

    Returns:
        bool: False when this account hadn't nominated it.
    """
    value = await fetch_value(
        connection,
        """
        DELETE FROM spotlight_nominations
        WHERE chart_id = $1 AND nominator_id = $2 AND removal = $3
        RETURNING chart_id
        """,
        chart_id,
        nominator_id,
        removal,
    )
    return value is not None


async def clear_nominations(connection: Connection, chart_id: str) -> None:
    """Remove every nomination of a chart, both kinds.

    Args:
        connection: Database connection.
        chart_id: Chart id.
    """
    await connection.execute("DELETE FROM spotlight_nominations WHERE chart_id = $1", chart_id)


async def count_nominations(connection: Connection, chart_id: str, removal: bool) -> int:
    """Count a chart's nominations of one kind.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        removal: Whether to count removal nominations.

    Returns:
        int: Nominations.
    """
    return int(
        await fetch_value(
            connection,
            "SELECT count(*) FROM spotlight_nominations WHERE chart_id = $1 AND removal = $2",
            chart_id,
            removal,
        )
    )


async def list_nominations(
    connection: Connection, chart_id: str, removal: bool
) -> list[NominationRow]:
    """List a chart's nominations of one kind, oldest first.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        removal: Whether to list removal nominations.

    Returns:
        list[NominationRow]: The nominations.
    """
    return await fetch_all(
        connection,
        NominationRow,
        """
        SELECT n.nominator_id, a.sonolus_username AS nominator_username,
            a.sonolus_handle AS nominator_handle, n.created_at
        FROM spotlight_nominations n JOIN accounts a ON a.sonolus_id = n.nominator_id
        WHERE n.chart_id = $1 AND n.removal = $2 ORDER BY n.created_at, n.nominator_id
        """,
        chart_id,
        removal,
    )


async def nominated_by(
    connection: Connection, chart_ids: list[str], nominator_id: str, removal: bool
) -> set[str]:
    """Find which of these charts an account nominated.

    Args:
        connection: Database connection.
        chart_ids: Chart ids.
        nominator_id: Nominating account.
        removal: Whether to look at removal nominations.

    Returns:
        set[str]: The nominated chart ids.
    """
    records = await connection.fetch(
        """
        SELECT chart_id FROM spotlight_nominations
        WHERE chart_id = ANY($1::text[]) AND nominator_id = $2 AND removal = $3
        """,
        chart_ids,
        nominator_id,
        removal,
    )
    return {record["chart_id"] for record in records}


async def list_nominated_charts(
    connection: Connection,
    removal: bool,
    page: int,
    page_size: int,
    viewer_id: str | None,
    see_hidden: bool,
) -> tuple[list[NominatedChartRow], int]:
    """List charts waiting for enough nominations that the viewer may see, most nominated first.

    Nominations wait on public charts that aren't Spotlight Charts yet, removal nominations on
    Spotlight Charts. Visibility follows chart_access.listable, before the page and the count.

    Args:
        connection: Database connection.
        removal: Whether to list removal nominations.
        page: Zero-based page.
        page_size: Charts per page.
        viewer_id: The viewer, whose own charts always count.
        see_hidden: Whether the viewer sees private charts and deleted owners' charts too.

    Returns:
        tuple[list[NominatedChartRow], int]: The page and the total count.
    """
    pending = """
        FROM spotlight_nominations n
        JOIN charts c ON c.id = n.chart_id
        JOIN accounts a ON a.sonolus_id = c.author
        WHERE n.removal = $1 AND c.deleted_at IS NULL AND (
            CASE WHEN $1 THEN c.chart_tier = 2 ELSE c.chart_tier < 2 AND c.status = 'PUBLIC' END
        ) AND ($2 OR c.author = $3 OR (c.status <> 'PRIVATE' AND a.deleted_at IS NULL))
    """
    rows = await fetch_all(
        connection,
        NominatedChartRow,
        f"""
        SELECT n.chart_id, count(*)::integer AS nominations, max(n.created_at) AS latest
        {pending}
        GROUP BY n.chart_id
        ORDER BY count(*) DESC, max(n.created_at) DESC, n.chart_id
        LIMIT $4 OFFSET $5
        """,
        removal,
        see_hidden,
        viewer_id,
        page_size,
        page * page_size,
    )
    total = await fetch_value(
        connection,
        f"SELECT count(DISTINCT n.chart_id) {pending}",
        removal,
        see_hidden,
        viewer_id,
    )
    return rows, int(total)
