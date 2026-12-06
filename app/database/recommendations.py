from datetime import datetime
from decimal import Decimal

from app.database.core import Connection, fetch_value

PUBLIC_CHART = """
    c.status = 'PUBLIC' AND c.deleted_at IS NULL
    AND EXISTS (SELECT 1 FROM accounts oa WHERE oa.sonolus_id = c.author AND oa.deleted_at IS NULL)
"""


async def last_run(connection: Connection, job: str) -> datetime | None:
    """Read when a periodic job last ran.

    Args:
        connection: Database connection.
        job: Job name.

    Returns:
        datetime | None: The time, None when it never ran.
    """
    return await fetch_value(connection, "SELECT ran_at FROM job_runs WHERE job = $1", job)


async def mark_run(connection: Connection, job: str, ran_at: datetime) -> None:
    """Store when a periodic job ran.

    Args:
        connection: Database connection.
        job: Job name.
        ran_at: The time.
    """
    await connection.execute(
        """
        INSERT INTO job_runs (job, ran_at) VALUES ($1, $2)
        ON CONFLICT (job) DO UPDATE SET ran_at = EXCLUDED.ran_at
        """,
        job,
        ran_at,
    )


async def rebuild_related(
    connection: Connection,
    since: datetime | None,
    stored: int,
    min_shared: int,
    recent_per_user: int,
    weights: tuple[float, float, float],
    shrinkage: float,
) -> int:
    """Recompute related charts from who liked, played and commented on what.

    Each account's latest engaged public charts count, weighted down the more charts it engaged
    with. Engagement with an account's own or shared charts and activity while the account held a
    staff permission are left out. Two charts are related by the cosine of their engagement over
    accounts, once enough accounts engaged with both, shrunk while few accounts engaged with both.

    Args:
        connection: Database connection inside a transaction.
        since: Only recompute charts engaged with after this, None to rebuild every chart.
        stored: Related charts kept per chart.
        min_shared: Accounts that must have engaged with both charts.
        recent_per_user: Latest engaged charts per account that count.
        weights: Weight of a like, a submitted replay and commenting.
        shrinkage: Shared accounts at which a cosine counts half.

    Returns:
        int: Charts whose related charts were recomputed.
    """
    like_weight, replay_weight, comment_weight = weights
    await connection.execute(
        """
        CREATE TEMP TABLE related_engaged ON COMMIT DROP AS
        WITH events AS (
            SELECT l.sonolus_id AS account, l.chart_id, $1::double precision AS weight, l.created_at
            FROM chart_likes l
            UNION ALL
            SELECT r.submitter, r.chart_id, $2::double precision, r.created_at
            FROM leaderboards r WHERE r.submitter IS NOT NULL
            UNION ALL
            SELECT m.commenter, m.chart_id, $3::double precision, MAX(m.created_at)
            FROM comments m
            WHERE m.commenter IS NOT NULL AND m.deleted_at IS NULL AND m.chart_id IS NOT NULL
            GROUP BY m.commenter, m.chart_id
        ), engaged AS (
            SELECT e.account, e.chart_id, SUM(e.weight) AS weight, MAX(e.created_at) AS latest
            FROM events e
            JOIN charts c ON c.id = e.chart_id
            JOIN accounts a ON a.sonolus_id = e.account
            WHERE c.status = 'PUBLIC' AND c.deleted_at IS NULL AND c.author <> e.account
              AND a.deleted_at IS NULL AND NOT COALESCE(a.banned, false)
              AND NOT EXISTS (
                  SELECT 1 FROM chart_collaborators cc
                  WHERE cc.chart_id = e.chart_id AND cc.sonolus_id = e.account
              )
              AND NOT EXISTS (
                  SELECT 1 FROM account_elevation_periods p
                  WHERE p.sonolus_id = e.account AND e.created_at >= p.started_at
                    AND (p.ended_at IS NULL OR e.created_at < p.ended_at)
              )
            GROUP BY e.account, e.chart_id
        ), ranked AS (
            SELECT account, chart_id, weight,
                   ROW_NUMBER() OVER (PARTITION BY account ORDER BY latest DESC, chart_id) AS position,
                   COUNT(*) OVER (PARTITION BY account) AS total
            FROM engaged
        )
        SELECT account, chart_id, weight,
               1.0 / ln(1 + LEAST(total, $4)) AS account_weight
        FROM ranked
        WHERE position <= $4 AND total >= 2
        """,
        like_weight,
        replay_weight,
        comment_weight,
        recent_per_user,
    )
    await connection.execute("CREATE INDEX ON related_engaged (account)")
    await connection.execute("CREATE INDEX ON related_engaged (chart_id)")
    await connection.execute("ANALYZE related_engaged")
    await connection.execute(
        """
        CREATE TEMP TABLE related_norms ON COMMIT DROP AS
        SELECT chart_id, sqrt(SUM(account_weight * weight * weight)) AS norm
        FROM related_engaged GROUP BY chart_id
        """
    )
    if since is None:
        await connection.execute(
            """
            CREATE TEMP TABLE related_targets ON COMMIT DROP AS
            SELECT chart_id FROM related_norms
            """
        )
    else:
        await connection.execute(
            """
            CREATE TEMP TABLE related_targets ON COMMIT DROP AS
            SELECT chart_id FROM chart_likes WHERE created_at > $1
            UNION SELECT chart_id FROM leaderboards WHERE created_at > $1 AND chart_id IS NOT NULL
            UNION SELECT chart_id FROM comments WHERE created_at > $1 AND chart_id IS NOT NULL
            """,
            since,
        )
    await connection.execute(
        """
        CREATE TEMP TABLE related_scores ON COMMIT DROP AS
        SELECT chart_id, related_id, score FROM (
            SELECT chart_id, related_id, score,
                   ROW_NUMBER() OVER (PARTITION BY chart_id ORDER BY score DESC, related_id) AS position
            FROM (
                SELECT pairs.chart_id, pairs.related_id,
                       pairs.dot / (na.norm * nb.norm) * pairs.shared / (pairs.shared + $3) AS score
                FROM (
                    SELECT x.chart_id, y.chart_id AS related_id,
                           SUM(x.account_weight * x.weight * y.weight) AS dot, COUNT(*) AS shared
                    FROM related_engaged x
                    JOIN related_engaged y ON y.account = x.account AND y.chart_id <> x.chart_id
                    WHERE x.chart_id IN (SELECT chart_id FROM related_targets)
                    GROUP BY x.chart_id, y.chart_id
                    HAVING COUNT(*) >= $1
                ) pairs
                JOIN related_norms na ON na.chart_id = pairs.chart_id
                JOIN related_norms nb ON nb.chart_id = pairs.related_id
            ) scored
        ) ranked
        WHERE position <= $2
        """,
        min_shared,
        stored,
        shrinkage,
    )
    if since is None:
        await connection.execute("DELETE FROM chart_related")
    else:
        await connection.execute(
            "DELETE FROM chart_related WHERE chart_id IN (SELECT chart_id FROM related_targets)"
        )
    await connection.execute(
        """
        INSERT INTO chart_related (chart_id, related_id, score)
        SELECT s.chart_id, s.related_id, s.score FROM related_scores s
        WHERE EXISTS (SELECT 1 FROM charts c WHERE c.id = s.chart_id)
          AND EXISTS (SELECT 1 FROM charts c WHERE c.id = s.related_id)
        """
    )
    return int(await fetch_value(connection, "SELECT COUNT(*) FROM related_targets"))


async def related_scores(connection: Connection, chart_ids: list[str]) -> dict[str, float]:
    """Sum the stored related chart scores of some charts.

    Args:
        connection: Database connection.
        chart_ids: Charts to find relatives of.

    Returns:
        dict[str, float]: Summed score per related chart.
    """
    if not chart_ids:
        return {}
    records = await connection.fetch(
        """
        SELECT related_id, SUM(score) AS score FROM chart_related
        WHERE chart_id = ANY($1::text[])
        GROUP BY related_id
        """,
        chart_ids,
    )
    return {record["related_id"]: float(record["score"]) for record in records}


async def similar_charts(
    connection: Connection,
    chart_id: str,
    tags: list[str],
    rating: Decimal,
    difficulty: str | None,
    limit: int,
) -> dict[str, float]:
    """Find public charts like a chart by content, for charts without enough engagement.

    Args:
        connection: Database connection.
        chart_id: The chart, left out.
        tags: Its official tags.
        rating: Its rating.
        difficulty: Its difficulty.
        limit: Most charts returned.

    Returns:
        dict[str, float]: Similarity per chart, roughly 0 to 1.
    """
    records = await connection.fetch(
        f"""
        SELECT c.id,
               (cardinality(ARRAY(SELECT unnest(c.tags) INTERSECT SELECT unnest($2::text[])))::double precision
                    / GREATEST(cardinality($2::text[]), 1)
                + CASE WHEN c.difficulty IS NOT DISTINCT FROM $4 THEN 0.5 ELSE 0 END
                + 0.5 * (1 - abs(c.rating - $3)::double precision / 3)
                + 0.1 * ln(1 + c.like_count)) / 2.0 AS score
        FROM charts c
        WHERE {PUBLIC_CHART}
          AND c.id <> $1
          AND c.rating BETWEEN $3 - 3 AND $3 + 3
        ORDER BY score DESC, c.id
        LIMIT $5
        """,
        chart_id,
        tags,
        rating,
        difficulty,
        limit,
    )
    return {record["id"]: float(record["score"]) for record in records}


async def recently_engaged(connection: Connection, sonolus_id: str, limit: int) -> list[str]:
    """List the charts an account most recently liked, played or commented on.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        limit: Most charts returned.

    Returns:
        list[str]: Chart ids, newest first.
    """
    records = await connection.fetch(
        """
        SELECT chart_id FROM (
            SELECT chart_id, created_at FROM chart_likes WHERE sonolus_id = $1
            UNION ALL
            SELECT chart_id, created_at FROM leaderboards WHERE submitter = $1
            UNION ALL
            SELECT chart_id, created_at FROM comments WHERE commenter = $1 AND chart_id IS NOT NULL
        ) events
        GROUP BY chart_id
        ORDER BY MAX(created_at) DESC
        LIMIT $2
        """,
        sonolus_id,
        limit,
    )
    return [record["chart_id"] for record in records]


async def engaged_or_member(
    connection: Connection, sonolus_id: str, chart_ids: list[str]
) -> set[str]:
    """Find which charts an account already liked, played, commented on, owns or collaborates on.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        chart_ids: Charts to check.

    Returns:
        set[str]: The ones it engaged with or belongs to.
    """
    if not chart_ids:
        return set()
    records = await connection.fetch(
        """
        SELECT id FROM charts WHERE id = ANY($2::text[]) AND author = $1
        UNION SELECT chart_id FROM chart_collaborators WHERE sonolus_id = $1 AND chart_id = ANY($2::text[])
        UNION SELECT chart_id FROM chart_likes WHERE sonolus_id = $1 AND chart_id = ANY($2::text[])
        UNION SELECT chart_id FROM leaderboards WHERE submitter = $1 AND chart_id = ANY($2::text[])
        UNION SELECT chart_id FROM comments WHERE commenter = $1 AND chart_id = ANY($2::text[])
        """,
        sonolus_id,
        chart_ids,
    )
    return {record[0] for record in records}


async def fresh_charts(
    connection: Connection, days: int, levels: list[int] | None, limit: int
) -> list[str]:
    """List recent public charts by their time-decayed likes.

    Args:
        connection: Database connection.
        days: Oldest publish age in days.
        levels: Only these levels, None for any.
        limit: Most charts returned.

    Returns:
        list[str]: Chart ids, best first.
    """
    level_filter = "" if levels is None else "AND floor(c.rating)::integer = ANY($3::integer[])"
    extra = [] if levels is None else [levels]
    records = await connection.fetch(
        f"""
        SELECT c.id FROM charts c
        WHERE {PUBLIC_CHART}
          AND c.published_at > CURRENT_TIMESTAMP - make_interval(days => $1)
          {level_filter}
        ORDER BY c.log_like_score DESC, c.id
        LIMIT $2
        """,
        days,
        limit,
        *extra,
    )
    return [record["id"] for record in records]


async def popular_charts(connection: Connection, limit: int) -> list[str]:
    """List public charts by their time-decayed likes, staff picks first among equals.

    Args:
        connection: Database connection.
        limit: Most charts returned.

    Returns:
        list[str]: Chart ids, best first.
    """
    records = await connection.fetch(
        f"""
        SELECT c.id FROM charts c
        WHERE {PUBLIC_CHART}
        ORDER BY c.log_like_score DESC, c.chart_tier DESC, c.id
        LIMIT $1
        """,
        limit,
    )
    return [record["id"] for record in records]


async def followed_charts(
    connection: Connection, followee_ids: list[str], days: int, limit: int
) -> list[str]:
    """List recent public charts owned by or crediting followed accounts.

    Args:
        connection: Database connection.
        followee_ids: Followed account ids.
        days: Oldest publish age in days.
        limit: Most charts returned.

    Returns:
        list[str]: Chart ids, newest first.
    """
    if not followee_ids:
        return []
    records = await connection.fetch(
        f"""
        SELECT c.id FROM charts c
        WHERE {PUBLIC_CHART}
          AND c.published_at > CURRENT_TIMESTAMP - make_interval(days => $2)
          AND (
              c.author = ANY ($1::text[])
              OR c.id = ANY (ARRAY(
                  SELECT cc.chart_id FROM chart_collaborators cc
                  WHERE cc.sonolus_id = ANY ($1::text[]) AND 'credit' = ANY (cc.permissions)
              ))
          )
        ORDER BY c.published_at DESC, c.id
        LIMIT $3
        """,
        followee_ids,
        days,
        limit,
    )
    return [record["id"] for record in records]


async def follow_candidates(
    connection: Connection, sonolus_id: str, limit: int
) -> dict[str, float]:
    """Score accounts followed by the accounts someone follows.

    Each followed account counts less the more accounts it follows itself.

    Args:
        connection: Database connection.
        sonolus_id: Account looking for people to follow.
        limit: Most accounts returned.

    Returns:
        dict[str, float]: Score per account.
    """
    records = await connection.fetch(
        """
        SELECT f2.followee_id, SUM(1.0 / ln(2 + middle.following_count)) AS score
        FROM account_follows f1
        JOIN accounts middle ON middle.sonolus_id = f1.followee_id
        JOIN account_follows f2 ON f2.follower_id = f1.followee_id
        WHERE f1.follower_id = $1 AND f2.followee_id <> $1
        GROUP BY f2.followee_id
        ORDER BY score DESC, f2.followee_id
        LIMIT $2
        """,
        sonolus_id,
        limit,
    )
    return {record["followee_id"]: float(record["score"]) for record in records}


async def popular_charters(connection: Connection, limit: int) -> dict[str, float]:
    """Score accounts by followers, then by likes on their public charts.

    Args:
        connection: Database connection.
        limit: Most accounts returned.

    Returns:
        dict[str, float]: Score per account, roughly 0 to 1.
    """
    records = await connection.fetch(
        """
        SELECT a.sonolus_id, ln(1 + a.follower_count) + 0.5 * ln(1 + likes.total) AS score
        FROM (
            SELECT c.author, SUM(c.like_count) AS total FROM charts c
            WHERE c.status = 'PUBLIC' AND c.deleted_at IS NULL
            GROUP BY c.author
            ORDER BY SUM(c.like_count) DESC
            LIMIT $1 * 5
        ) likes
        JOIN accounts a ON a.sonolus_id = likes.author
        ORDER BY score DESC, a.sonolus_id
        LIMIT $1
        """,
        limit,
    )
    top = max((float(record["score"]) for record in records), default=0.0)
    return {
        record["sonolus_id"]: float(record["score"]) / top if top > 0 else 0.0 for record in records
    }


async def suggestable(
    connection: Connection, sonolus_id: str, candidate_ids: list[str]
) -> list[str]:
    """Keep the candidates an account could follow: active charters it doesn't follow or block.

    Args:
        connection: Database connection.
        sonolus_id: Account looking for people to follow.
        candidate_ids: Candidate account ids.

    Returns:
        list[str]: The remaining candidates.
    """
    if not candidate_ids:
        return []
    records = await connection.fetch(
        """
        SELECT a.sonolus_id FROM accounts a
        WHERE a.sonolus_id = ANY($2::text[])
          AND a.sonolus_id <> $1
          AND a.deleted_at IS NULL AND NOT COALESCE(a.banned, false)
          AND NOT EXISTS (
              SELECT 1 FROM account_follows f WHERE f.follower_id = $1 AND f.followee_id = a.sonolus_id
          )
          AND NOT EXISTS (
              SELECT 1 FROM account_blocks b
              WHERE (b.blocker_id = $1 AND b.blocked_id = a.sonolus_id)
                 OR (b.blocker_id = a.sonolus_id AND b.blocked_id = $1)
          )
          AND EXISTS (
              SELECT 1 FROM charts c
              WHERE c.author = a.sonolus_id AND c.status = 'PUBLIC' AND c.deleted_at IS NULL
          )
        """,
        sonolus_id,
        candidate_ids,
    )
    return [record["sonolus_id"] for record in records]
