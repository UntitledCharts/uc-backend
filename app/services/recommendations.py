import logging
import math
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from app.context import AppContext
from app.database import accounts as accounts_db
from app.database import charts as charts_db
from app.database import interests as interests_db
from app.database import recommendations as recommendations_db
from app.database.accounts import AccountRow
from app.database.charts import ChartRow
from app.database.core import Connection
from app.services import interests
from app.services.interests import Preferences, Profile
from app.settings import RecommendationConstants

logger = logging.getLogger("uc.backend.recommendations")

SITE_SHARES_SECONDS = 300.0
RELATED_FULL_JOB = "related_full"
RELATED_JOB = "related"
SITE_SHARES_JOB = "site_shares"
SEED_CHARTS = 20

_site_shares: tuple[float, dict[tuple[str, str], float]] | None = None


async def site_shares(connection: Connection) -> dict[tuple[str, str], float]:
    """Read the site-wide tag and tier shares, cached for a few minutes.

    Args:
        connection: Database connection.

    Returns:
        dict[tuple[str, str], float]: Share per kind and key.
    """
    global _site_shares
    now = time.monotonic()
    if _site_shares is None or _site_shares[0] < now:
        _site_shares = (now + SITE_SHARES_SECONDS, await interests_db.get_site_shares(connection))
    return _site_shares[1]


async def preferences_of(connection: Connection, profile: Profile | None) -> Preferences | None:
    """Turn a profile into preferences against the current site shares.

    Args:
        connection: Database connection.
        profile: The profile, None when tracking is off.

    Returns:
        Preferences | None: The preferences, None without a usable profile.
    """
    if profile is None or profile.empty:
        return None
    return interests.preferences(profile, await site_shares(connection))


def visible(row: ChartRow, hidden_owners: set[str]) -> bool:
    """Check whether a chart can be recommended.

    Args:
        row: The chart.
        hidden_owners: Owners the viewer blocked.

    Returns:
        bool: Whether it's public, not deleted and not by a blocked or deleted owner.
    """
    return (
        row.status == "PUBLIC"
        and row.deleted_at is None
        and row.account_deleted_at is None
        and row.author not in hidden_owners
    )


def diversify(scored: list[tuple[float, ChartRow]], count: int, per_charter: int) -> list[ChartRow]:
    """Take the best charts, at most a few per owner.

    Args:
        scored: Charts with scores.
        count: Charts returned.
        per_charter: Most charts of one owner.

    Returns:
        list[ChartRow]: The charts, best first.
    """
    picked: list[ChartRow] = []
    taken: dict[str, int] = {}
    for _, row in sorted(scored, key=lambda item: (-item[0], item[1].id)):
        if taken.get(row.author, 0) >= per_charter:
            continue
        taken[row.author] = taken.get(row.author, 0) + 1
        picked.append(row)
        if len(picked) >= count:
            break
    return picked


async def _finish(
    connection: Connection, rows: list[ChartRow], viewer_id: str | None
) -> list[ChartRow]:
    """Add the viewer's likes and permissions to charts about to be returned.

    Args:
        connection: Database connection.
        rows: Charts.
        viewer_id: Viewer.

    Returns:
        list[ChartRow]: The charts.
    """
    rows = await charts_db.attach_extras(connection, rows, viewer_id)
    return await charts_db.mark_liked(connection, rows, viewer_id)


async def related(
    connection: Connection,
    constants: RecommendationConstants,
    chart: ChartRow,
    viewer_id: str | None,
    hidden_owners: list[str],
) -> list[ChartRow]:
    """Find charts related to a chart.

    Charts engaged with by the same accounts come first; charts with too little engagement are
    filled up with charts alike in tags, level and difficulty.

    Args:
        connection: Database connection.
        constants: Recommendation constants.
        chart: The chart.
        viewer_id: Viewer, for likes and permissions.
        hidden_owners: Owners the viewer blocked.

    Returns:
        list[ChartRow]: Related charts, best first.
    """
    scores = await recommendations_db.related_scores(connection, [chart.id])
    scores.pop(chart.id, None)
    hidden = set(hidden_owners)
    rows = await charts_db.get_charts(connection, list(scores))
    shown = {row.id: row for row in rows.values() if visible(row, hidden)}
    if len(shown) < constants.related_shown * 2:
        similar = await recommendations_db.similar_charts(
            connection,
            chart.id,
            chart.tags,
            chart.rating,
            chart.difficulty,
            hidden_owners,
            constants.related_shown * 3,
        )
        extra = await charts_db.get_charts(
            connection, [chart_id for chart_id in similar if chart_id not in shown]
        )
        for row in extra.values():
            if visible(row, hidden):
                shown[row.id] = row
                scores[row.id] = constants.related_content_weight * similar[row.id]
    scored = [(scores[row.id], row) for row in shown.values()]
    picked = diversify(scored, constants.related_shown, constants.max_per_charter)
    return await _finish(connection, picked, viewer_id)


def _normalized(values: dict[str, float]) -> dict[str, float]:
    """Scale scores so the best is 1.

    Args:
        values: Scores.

    Returns:
        dict[str, float]: Scaled scores.
    """
    top = max(values.values(), default=0.0)
    return {key: value / top for key, value in values.items()} if top > 0 else {}


def favourite_levels(prefs: Preferences | None) -> list[int] | None:
    """Pick the levels an account plays most.

    Args:
        prefs: Preferences.

    Returns:
        list[int] | None: Levels holding most of the weight, None without preferences.
    """
    if prefs is None or not prefs.levels:
        return None
    levels: list[int] = []
    total = 0.0
    for level, share in sorted(prefs.levels.items(), key=lambda item: -item[1]):
        levels.append(level)
        total += share
        if total >= 0.8:
            break
    return levels


async def for_you(
    connection: Connection,
    constants: RecommendationConstants,
    viewer_id: str | None,
    profile: Profile | None,
    seed_chart_ids: list[str],
    followee_ids: list[str],
    hidden_owners: list[str],
) -> list[ChartRow]:
    """Pick charts for someone from what they engaged with, their interests and who they follow.

    Without anything to go on it falls back to popular charts.

    Args:
        connection: Database connection.
        constants: Recommendation constants.
        viewer_id: Logged in viewer, None for a logged-out browser.
        profile: Interests, None when unknown or tracking is off.
        seed_chart_ids: Charts recently engaged with, newest first.
        followee_ids: Accounts followed.
        hidden_owners: Owners blocked.

    Returns:
        list[ChartRow]: The charts, best first.
    """
    prefs = await preferences_of(connection, profile)
    pool = constants.for_you_candidates
    days = constants.for_you_recent_days
    collaborative = _normalized(
        await recommendations_db.related_scores(connection, seed_chart_ids[:SEED_CHARTS])
    )
    unknown = await recommendations_db.recommendable(
        connection, list(collaborative), viewer_id, hidden_owners, seed_chart_ids
    )
    fresh = await recommendations_db.fresh_charts(
        connection,
        days,
        favourite_levels(prefs),
        pool // 3,
        viewer_id,
        hidden_owners,
        seed_chart_ids,
    )
    followed = await recommendations_db.followed_charts(
        connection, followee_ids, days, pool // 4, viewer_id, hidden_owners, seed_chart_ids
    )
    popular = await recommendations_db.popular_charts(
        connection, pool // 3, viewer_id, hidden_owners, seed_chart_ids
    )
    candidates = list(
        dict.fromkeys(
            [
                *sorted(unknown, key=lambda key: (-collaborative[key], key))[: pool // 3],
                *fresh,
                *followed,
                *popular,
            ]
        )
    )
    rows = await charts_db.get_charts(connection, candidates)
    hidden = set(hidden_owners)
    shown = [row for row in rows.values() if visible(row, hidden)]
    by_followees = await recommendations_db.by_accounts(
        connection, followee_ids, [row.id for row in shown]
    )
    top_like = max((row.log_like_score for row in shown), default=0.0)
    now = datetime.now(timezone.utc)

    def score(row: ChartRow) -> float:
        value = constants.for_you_collaborative_weight * collaborative.get(row.id, 0.0)
        if prefs is not None:
            value += constants.for_you_preference_weight * prefs.match(row)
        if row.id in by_followees:
            value += constants.for_you_followed_weight
        if top_like > 0:
            value += constants.for_you_popularity_weight * max(row.log_like_score, 0.0) / top_like
        if row.published_at is not None:
            age_days = max((now - row.published_at).total_seconds() / 86400, 0.0)
            value += constants.for_you_freshness_weight * math.exp(
                -age_days / constants.for_you_freshness_days
            )
        return value

    picked = diversify(
        [(score(row), row) for row in shown], constants.for_you_count, constants.max_per_charter
    )
    return await _finish(connection, picked, viewer_id)


async def follow_suggestions(
    connection: Connection,
    constants: RecommendationConstants,
    viewer_id: str,
    profile: Profile | None,
) -> list[AccountRow]:
    """Suggest charters to follow.

    Accounts followed by followed accounts and owners of charts the viewer engages with come first,
    then popular charters.

    Args:
        connection: Database connection.
        constants: Recommendation constants.
        viewer_id: Viewer.
        profile: Viewer's interests, None when tracking is off.

    Returns:
        list[AccountRow]: Suggested accounts, best first.
    """
    count = constants.follow_suggestions
    scores: dict[str, float] = {}

    def add(values: dict[str, float], weight: float) -> None:
        for key, value in _normalized(values).items():
            scores[key] = scores.get(key, 0.0) + weight * value

    add(await recommendations_db.follow_candidates(connection, viewer_id, count * 5), 1.0)
    if profile is not None:
        add({key: score for (kind, key), score in profile.scores.items() if kind == "charter"}, 1.0)
    add(await recommendations_db.popular_charters(connection, viewer_id, count * 3), 0.3)
    allowed = await recommendations_db.suggestable(connection, viewer_id, list(scores))
    ranked = sorted(allowed, key=lambda key: (-scores[key], key))[:count]
    accounts = await accounts_db.get_accounts(connection, ranked)
    return [accounts[key] for key in ranked if key in accounts]


async def _due(
    connection: Connection, job: str, interval: timedelta, now: datetime
) -> tuple[bool, datetime | None]:
    """Check whether a periodic job should run.

    Args:
        connection: Database connection.
        job: Job name.
        interval: Time between runs.
        now: Current time.

    Returns:
        tuple[bool, datetime | None]: Whether it's due and when it last ran.
    """
    last = await recommendations_db.last_run(connection, job)
    return last is None or now - last >= interval, last


async def _run_job(
    context: AppContext,
    job: str,
    interval: timedelta,
    work: Callable[[Connection, datetime | None, datetime], Awaitable[None]],
) -> bool:
    """Run a periodic job in one transaction when it's due, recording the run.

    Args:
        context: App context.
        job: Job name.
        interval: Time between runs.
        work: Job body, given the connection, the previous run time and this run's start.

    Returns:
        bool: Whether it ran.
    """
    now = datetime.now(timezone.utc)
    async with context.database.connection() as connection:
        due, _ = await _due(connection, job, interval, now)
    if not due:
        return False
    async with context.database.transaction() as connection:
        due, last = await _due(connection, job, interval, now)
        if not due:
            return False
        await work(connection, last, now)
        await recommendations_db.mark_run(connection, job, now)
    return True


async def refresh_related(context: AppContext) -> None:
    """Rebuild related charts fully every few days and incrementally in between.

    Args:
        context: App context.
    """
    constants = context.constants.recommendations
    stored = constants.related_stored
    min_shared = constants.related_min_shared_users
    recent = constants.related_recent_per_user
    weights = (
        constants.related_like_weight,
        constants.related_replay_weight,
        constants.related_comment_weight,
    )
    shrinkage = constants.related_shrinkage
    started = time.monotonic()

    async def full(connection: Connection, _: datetime | None, now: datetime) -> None:
        count = await recommendations_db.rebuild_related(
            connection, None, stored, min_shared, recent, weights, shrinkage
        )
        await recommendations_db.mark_run(connection, RELATED_JOB, now)
        logger.info(
            "rebuilt related charts of %d charts in %.1fs", count, time.monotonic() - started
        )

    if await _run_job(context, RELATED_FULL_JOB, timedelta(days=constants.related_full_days), full):
        return

    async def incremental(connection: Connection, last: datetime | None, _: datetime) -> None:
        count = await recommendations_db.rebuild_related(
            connection, last, stored, min_shared, recent, weights, shrinkage
        )
        logger.info(
            "updated related charts of %d charts in %.1fs", count, time.monotonic() - started
        )

    await _run_job(
        context, RELATED_JOB, timedelta(minutes=constants.related_interval_minutes), incremental
    )


async def refresh_site_shares(context: AppContext) -> None:
    """Recompute the site-wide tag and tier shares when they're old enough.

    Args:
        context: App context.
    """

    async def work(connection: Connection, _: datetime | None, __: datetime) -> None:
        await interests_db.refresh_site_shares(connection)

    await _run_job(
        context,
        SITE_SHARES_JOB,
        timedelta(hours=context.constants.recommendations.site_shares_hours),
        work,
    )
