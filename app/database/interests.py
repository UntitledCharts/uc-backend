from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.database.core import Connection, fetch_value
from app.tags import AUTOMATIC_TAGS

InterestKind = Literal["tag", "level", "difficulty", "charter", "tier"]


class InterestStateRow(BaseModel):
    """An account's tracking clocks.

    Attributes:
        sonolus_id: Account id.
        clock: Total action weight so far; interests decay against it.
        seen: Decayed weight of charts engaged with, for automatic tag shares.
        reviewed_seen: Decayed weight of reviewed charts engaged with, for tag and tier shares.
        updated_at: Last change.
    """

    sonolus_id: str
    clock: float
    seen: float
    reviewed_seen: float
    updated_at: datetime


class InterestRow(BaseModel):
    """One interest of an account.

    Attributes:
        kind: tag, level, difficulty, charter or tier.
        key: Tag name, level, difficulty name, owner account id or tier number.
        score: Weight at clock.
        clock: The account's clock when the score was last changed.
    """

    kind: InterestKind
    key: str
    score: float
    clock: float


async def tracking_allowed(connection: Connection, sonolus_id: str, interests: bool) -> bool:
    """Check whether an account's activity may be recorded, or its interests used.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        interests: Whether this is recording, which also stops while the account holds any staff
            permission; using what's stored only follows the setting.

    Returns:
        bool: Whether it's allowed.
    """
    return bool(
        await fetch_value(
            connection,
            """
            SELECT COALESCE((
                SELECT (settings ->> 'interest_tracking')::boolean
                FROM account_settings WHERE sonolus_id = $1
            ), true)
            AND NOT ($2 AND EXISTS (SELECT 1 FROM account_permissions WHERE sonolus_id = $1))
            """,
            sonolus_id,
            interests,
        )
    )


async def chart_context(
    connection: Connection, sonolus_id: str, chart_id: str
) -> tuple[bool, bool, bool] | None:
    """Read what decides how an action on a chart is recorded.

    Args:
        connection: Database connection.
        sonolus_id: Acting account id.
        chart_id: Chart id.

    Returns:
        tuple[bool, bool, bool] | None: Whether interest tracking is allowed, whether a reviewer
            reviewed the chart's current revision and whether the account owns or collaborates on
            the chart; None when the chart doesn't exist.
    """
    record = await connection.fetchrow(
        """
        SELECT
            COALESCE((
                SELECT (settings ->> 'interest_tracking')::boolean
                FROM account_settings WHERE sonolus_id = $1
            ), true)
            AND NOT EXISTS (SELECT 1 FROM account_permissions WHERE sonolus_id = $1) AS allowed,
            EXISTS (
                SELECT 1 FROM chart_reviews r WHERE r.chart_id = c.id AND r.revision = c.revision
            ) AS reviewed,
            c.author = $1 OR EXISTS (
                SELECT 1 FROM chart_collaborators cc WHERE cc.chart_id = c.id AND cc.sonolus_id = $1
            ) AS member
        FROM charts c WHERE c.id = $2
        """,
        sonolus_id,
        chart_id,
    )
    if record is None:
        return None
    return bool(record["allowed"]), bool(record["reviewed"]), bool(record["member"])


async def reviewed_charts(connection: Connection, chart_ids: list[str]) -> set[str]:
    """Find which charts a reviewer reviewed at their current revision.

    Args:
        connection: Database connection.
        chart_ids: Chart ids.

    Returns:
        set[str]: The reviewed ones.
    """
    if not chart_ids:
        return set()
    records = await connection.fetch(
        """
        SELECT c.id FROM charts c
        WHERE c.id = ANY($1::text[])
          AND EXISTS (SELECT 1 FROM chart_reviews r WHERE r.chart_id = c.id AND r.revision = c.revision)
        """,
        chart_ids,
    )
    return {record["id"] for record in records}


async def add_interests(
    connection: Connection,
    sonolus_id: str,
    signals: dict[tuple[InterestKind, str], float],
    clock_weight: float,
    seen: float,
    reviewed_seen: float,
    half_life: float,
) -> None:
    """Advance an account's clock and add weight to its interests, decaying what was there.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        signals: Weight added per interest.
        clock_weight: How far the account's clock moves.
        seen: Weight added to the engaged charts count.
        reviewed_seen: Weight added to the engaged reviewed charts count.
        half_life: Clock distance over which a weight halves.
    """
    kinds = [kind for kind, _ in signals]
    keys = [key for _, key in signals]
    weights = list(signals.values())
    await connection.execute(
        """
        WITH state AS (
            INSERT INTO account_interest_state AS s (sonolus_id, clock, seen, reviewed_seen)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (sonolus_id) DO UPDATE SET
                clock = s.clock + $2,
                seen = s.seen * power(0.5, $2 / $5) + $3,
                reviewed_seen = s.reviewed_seen * power(0.5, $2 / $5) + $4,
                updated_at = CURRENT_TIMESTAMP
            RETURNING clock
        )
        INSERT INTO account_interests AS i (sonolus_id, kind, key, score, clock)
        SELECT $1, signal.kind, signal.key, signal.weight, (SELECT clock FROM state)
        FROM unnest($6::text[], $7::text[], $8::double precision[]) AS signal(kind, key, weight)
        ON CONFLICT (sonolus_id, kind, key) DO UPDATE SET
            score = i.score * power(0.5, (EXCLUDED.clock - i.clock) / $5) + EXCLUDED.score,
            clock = EXCLUDED.clock
        """,
        sonolus_id,
        clock_weight,
        seen,
        reviewed_seen,
        half_life,
        kinds,
        keys,
        weights,
    )


async def get_profile(
    connection: Connection, sonolus_id: str
) -> tuple[InterestStateRow | None, list[InterestRow]]:
    """Fetch an account's tracking clocks and interests together, from one snapshot.

    Args:
        connection: Database connection.
        sonolus_id: Account id.

    Returns:
        tuple[InterestStateRow | None, list[InterestRow]]: The clocks, None before anything was
            recorded, and the interests with scores as last stored.
    """
    records = await connection.fetch(
        """
        SELECT s.sonolus_id, s.clock AS state_clock, s.seen, s.reviewed_seen, s.updated_at,
               i.kind, i.key, i.score, i.clock
        FROM account_interest_state s
        LEFT JOIN account_interests i ON i.sonolus_id = s.sonolus_id
        WHERE s.sonolus_id = $1
        """,
        sonolus_id,
    )
    if not records:
        return None, []
    first = records[0]
    state = InterestStateRow(
        sonolus_id=first["sonolus_id"],
        clock=first["state_clock"],
        seen=first["seen"],
        reviewed_seen=first["reviewed_seen"],
        updated_at=first["updated_at"],
    )
    rows = [
        InterestRow(
            kind=record["kind"], key=record["key"], score=record["score"], clock=record["clock"]
        )
        for record in records
        if record["kind"] is not None
    ]
    return state, rows


async def wipe(connection: Connection, sonolus_id: str) -> None:
    """Delete everything tracked about an account's interests.

    The clock row goes first: a recording already holding it finishes and is deleted with the
    rest, and a later one waits and starts a fresh profile.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
    """
    for statement in (
        "DELETE FROM account_interest_state WHERE sonolus_id = $1",
        "DELETE FROM account_interests WHERE sonolus_id = $1",
    ):
        await connection.execute(statement, sonolus_id)


async def get_site_shares(connection: Connection) -> dict[tuple[str, str], float]:
    """Fetch the site-wide tag and tier shares.

    Args:
        connection: Database connection.

    Returns:
        dict[tuple[str, str], float]: Share per kind and key.
    """
    records = await connection.fetch("SELECT kind, key, share FROM site_shares")
    return {(record["kind"], record["key"]): float(record["share"]) for record in records}


async def refresh_site_shares(connection: Connection) -> None:
    """Recompute the site-wide tag and tier shares.

    Manual tags and tiers are shares of reviewed public charts, automatic tags of every public
    chart, matching which charts count for an account's own shares.

    Args:
        connection: Database connection inside a transaction.
    """
    await connection.execute("DELETE FROM site_shares")
    await connection.execute(
        """
        WITH public_charts AS (
            SELECT c.id, c.tags, c.chart_tier,
                   EXISTS (
                       SELECT 1 FROM chart_reviews r WHERE r.chart_id = c.id AND r.revision = c.revision
                   ) AS reviewed
            FROM charts c
            JOIN accounts a ON a.sonolus_id = c.author
            WHERE c.status = 'PUBLIC' AND c.deleted_at IS NULL AND a.deleted_at IS NULL
        ), totals AS (
            SELECT COUNT(*) AS everything, COUNT(*) FILTER (WHERE reviewed) AS reviewed
            FROM public_charts
        )
        INSERT INTO site_shares (kind, key, share)
        SELECT 'tag', tag.name,
               COUNT(*)::double precision / GREATEST(
                   CASE WHEN tag.name = ANY ($1::text[]) THEN totals.everything ELSE totals.reviewed END, 1
               )
        FROM public_charts p
        CROSS JOIN LATERAL unnest(p.tags) AS tag(name)
        CROSS JOIN totals
        WHERE p.reviewed OR tag.name = ANY ($1::text[])
        GROUP BY tag.name, totals.everything, totals.reviewed
        UNION ALL
        SELECT 'tier', p.chart_tier::text, COUNT(*)::double precision / GREATEST(totals.reviewed, 1)
        FROM public_charts p CROSS JOIN totals
        WHERE p.reviewed
        GROUP BY p.chart_tier, totals.reviewed
        """,
        list(AUTOMATIC_TAGS),
    )
