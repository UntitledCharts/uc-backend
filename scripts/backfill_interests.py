import argparse
import asyncio
import json
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

import asyncpg

from app.database.core import Connection, Database
from app.database.interests import InterestKind
from app.services import interests
from app.services.interests import Activity, ChartAction, Profile
from app.settings import InterestConstants
from app.tags import manual_part
from scripts._common import (
    add_config_argument,
    add_constants_argument,
    read_config,
    read_constants,
    small_pool,
)

JOB = "backfill_interests"
EPOCH = datetime.min.replace(tzinfo=timezone.utc)
CHART_ACTIONS: dict[str, ChartAction] = {"like": "like", "replay": "replay", "comment": "comment"}

CHARTS_QUERY = """
    SELECT c.id, c.author, c.rating, c.difficulty, c.tags, c.chart_tier,
           EXISTS (
               SELECT 1 FROM chart_reviews r WHERE r.chart_id = c.id AND r.revision = c.revision
           ) AS reviewed,
           ARRAY(SELECT cc.sonolus_id FROM chart_collaborators cc WHERE cc.chart_id = c.id) AS members
    FROM charts c
    WHERE c.deleted_at IS NULL AND c.author IS NOT NULL
"""

EVENTS_QUERY = """
    SELECT account, chart_id, action, created_at FROM (
        SELECT sonolus_id AS account, chart_id, 'like' AS action, created_at FROM chart_likes
        UNION ALL
        SELECT submitter, chart_id, 'replay', MIN(created_at) FROM leaderboards
        WHERE submitter IS NOT NULL AND chart_id IS NOT NULL
        GROUP BY submitter, chart_id
        UNION ALL
        SELECT commenter, chart_id, 'comment', MIN(created_at) FROM comments
        WHERE commenter IS NOT NULL AND chart_id IS NOT NULL
        GROUP BY commenter, chart_id
        UNION ALL
        SELECT author, id, 'own', created_at FROM charts WHERE author IS NOT NULL
    ) events
    ORDER BY account, created_at NULLS FIRST, chart_id, action
"""

SKIPPED_ACCOUNTS_QUERY = """
    SELECT a.sonolus_id FROM accounts a
    LEFT JOIN account_settings s ON s.sonolus_id = a.sonolus_id
    WHERE a.deleted_at IS NOT NULL
       OR COALESCE((s.settings ->> 'interest_tracking')::boolean, true) = false
"""


@dataclass(frozen=True)
class StoredChart:
    """A chart as interest recording sees it.

    Attributes:
        id: Chart id.
        author: Owner account id.
        rating: Rating.
        difficulty: Difficulty name.
        tags: Official tags.
        chart_tier: Staff tier.
        reviewed: Whether a reviewer reviewed the current revision.
        members: Collaborator account ids.
    """

    id: str
    author: str
    rating: Decimal
    difficulty: str | None
    tags: list[str]
    chart_tier: int
    reviewed: bool
    members: frozenset[str]


@dataclass
class Totals:
    """What a run found.

    Attributes:
        accounts: Accounts given interests.
        events: Events counted.
        skipped: Events left out.
    """

    accounts: int = 0
    events: int = 0
    skipped: int = 0


def in_period(periods: list[tuple[datetime, datetime | None]], moment: datetime | None) -> bool:
    """Check whether a moment falls in one of an account's staff periods.

    Args:
        periods: Start and end of each period, end None while it lasts.
        moment: Event time, None when unknown.

    Returns:
        bool: Whether the event happened while the account was staff.
    """
    when = moment or EPOCH
    return any(start <= when and (end is None or when < end) for start, end in periods)


def event_activity(
    chart: StoredChart, account: str, action: str, constants: InterestConstants
) -> Activity | None:
    """Work out what one historic event adds.

    Args:
        chart: The chart.
        account: Acting account id.
        action: like, replay, comment or own.
        constants: Interest constants.

    Returns:
        Activity | None: The additions, None when the event doesn't count.
    """
    if action == "own":
        if chart.author != account:
            return None
        return interests.own_chart_activity(
            constants.weights.own_chart, manual_part(chart.tags), chart.rating, chart.difficulty
        )
    if chart.author == account or account in chart.members:
        return None
    chart_action = CHART_ACTIONS[action]
    return interests.chart_activity(
        chart, chart_action, getattr(constants.weights, chart_action), chart.reviewed
    )


async def build(
    connection: Connection, constants: InterestConstants
) -> tuple[dict[str, Profile], Totals]:
    """Replay every historic event into in-memory profiles.

    Args:
        connection: Database connection.
        constants: Interest constants.

    Returns:
        tuple[dict[str, Profile], Totals]: Profiles by account.
    """
    charts = {
        record["id"]: StoredChart(
            id=record["id"],
            author=record["author"],
            rating=record["rating"],
            difficulty=record["difficulty"],
            tags=list(record["tags"] or []),
            chart_tier=record["chart_tier"],
            reviewed=record["reviewed"],
            members=frozenset(record["members"]),
        )
        for record in await connection.fetch(CHARTS_QUERY)
    }
    skipped_accounts = {record[0] for record in await connection.fetch(SKIPPED_ACCOUNTS_QUERY)}
    periods: dict[str, list[tuple[datetime, datetime | None]]] = defaultdict(list)
    for record in await connection.fetch(
        "SELECT sonolus_id, started_at, ended_at FROM account_elevation_periods"
    ):
        periods[record["sonolus_id"]].append((record["started_at"], record["ended_at"]))
    totals = Totals()
    profiles: dict[str, Profile] = {}
    for record in await connection.fetch(EVENTS_QUERY):
        account = record["account"]
        chart = charts.get(record["chart_id"])
        activity = (
            None
            if chart is None
            or account in skipped_accounts
            or in_period(periods.get(account, []), record["created_at"])
            else event_activity(chart, account, record["action"], constants)
        )
        if activity is None:
            totals.skipped += 1
            continue
        totals.events += 1
        interests.apply(
            profiles.setdefault(account, Profile()), activity, constants.half_life_actions
        )
    totals.accounts = len(profiles)
    return profiles, totals


async def store(
    connection: Connection,
    constants: InterestConstants,
    profiles: dict[str, Profile],
) -> None:
    """Merge the historic profiles under what's already stored.

    Stored interests, like the opens the migration converted, count as newer than every historic
    event. Settings and interest writes wait until it commits, and accounts that opted out or were
    deleted since the profiles were built are left out.

    Args:
        connection: Database connection inside a transaction.
        constants: Interest constants.
        profiles: Historic profiles by account.
    """
    await connection.execute(
        "LOCK TABLE account_settings, account_interest_state, account_interests"
        " IN SHARE ROW EXCLUSIVE MODE"
    )
    skipped_accounts = {record[0] for record in await connection.fetch(SKIPPED_ACCOUNTS_QUERY)}
    half_life = constants.half_life_actions
    existing_state = {
        record["sonolus_id"]: record
        for record in await connection.fetch(
            "SELECT sonolus_id, clock, seen, reviewed_seen FROM account_interest_state"
        )
    }
    existing: dict[str, dict[tuple[InterestKind, str], tuple[float, float]]] = defaultdict(dict)
    for record in await connection.fetch(
        "SELECT sonolus_id, kind, key, score, clock FROM account_interests"
    ):
        existing[record["sonolus_id"]][(record["kind"], record["key"])] = (
            record["score"],
            record["clock"],
        )
    state_rows: list[tuple[str, float, float, float]] = []
    interest_rows: list[tuple[str, str, str, float, float]] = []
    for account, profile in profiles.items():
        if account in skipped_accounts:
            continue
        stored = existing_state.get(account)
        later = float(stored["clock"]) if stored else 0.0
        decay = 0.5 ** (later / half_life)
        clock = profile.clock + later
        scores = {key: score * decay for key, score in profile.scores.items()}
        for key, (score, then) in existing.get(account, {}).items():
            scores[key] = scores.get(key, 0.0) + score * 0.5 ** ((later - then) / half_life)
        state_rows.append(
            (
                account,
                clock,
                profile.seen * decay + (float(stored["seen"]) if stored else 0.0),
                profile.reviewed_seen * decay + (float(stored["reviewed_seen"]) if stored else 0.0),
            )
        )
        interest_rows.extend(
            (account, kind, key, score, clock) for (kind, key), score in scores.items()
        )
    await connection.executemany(
        """
        INSERT INTO account_interest_state (sonolus_id, clock, seen, reviewed_seen)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (sonolus_id) DO UPDATE SET
            clock = EXCLUDED.clock, seen = EXCLUDED.seen, reviewed_seen = EXCLUDED.reviewed_seen,
            updated_at = CURRENT_TIMESTAMP
        """,
        state_rows,
    )
    await connection.executemany(
        """
        INSERT INTO account_interests (sonolus_id, kind, key, score, clock)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (sonolus_id, kind, key) DO UPDATE SET score = EXCLUDED.score, clock = EXCLUDED.clock
        """,
        interest_rows,
    )
    await connection.execute(
        "INSERT INTO job_runs (job, ran_at) VALUES ($1, CURRENT_TIMESTAMP)",
        JOB,
    )


async def run(args: argparse.Namespace) -> None:
    """Build interests from historic activity and store them when asked.

    Args:
        args: Parsed command line.
    """
    config = read_config(args.config)
    constants = read_constants(args.constants).interests
    database = Database()
    await database.open(small_pool(config.database, 1))
    try:
        async with database.connection() as connection:
            if await connection.fetchval("SELECT ran_at FROM job_runs WHERE job = $1", JOB):
                raise SystemExit(
                    "Interests were already backfilled; running again would count twice."
                )
            started = time.monotonic()
            profiles, totals = await build(connection, constants)
        print(
            json.dumps(
                {
                    "accounts": totals.accounts,
                    "events": totals.events,
                    "skipped_events": totals.skipped,
                    "seconds": round(time.monotonic() - started, 1),
                },
                indent=2,
            )
        )
        if not args.apply:
            print("Dry run, nothing was changed. Re-run with --apply.")
            return
        async with database.transaction() as connection:
            await store(connection, constants, profiles)
        print("Stored.")
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as error:
        raise SystemExit(f"database error: {error!r}") from None
    finally:
        await database.close()


def main() -> None:
    """Parse the command line and run the backfill."""
    parser = argparse.ArgumentParser(
        description=(
            "Give every account interests from its likes, replays, comments and own "
            "charts so far, under the opens migration 11 converted. Run once, right after deploying "
            "migration 11. Dry run by default."
        )
    )
    add_config_argument(parser)
    add_constants_argument(parser)
    parser.add_argument("--apply", action="store_true", help="store the interests")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
