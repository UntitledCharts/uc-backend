import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from app.context import AppContext
from app.database import accounts as accounts_db
from app.database import charts as charts_db
from app.database import login_requests as login_requests_db
from app.database import notifications as notifications_db
from app.database import oauth as oauth_db
from app.database import promotions as promotions_db
from app.database import sessions as sessions_db
from app.models import present
from app.services import notify, og_cache, purge, recommendations

logger = logging.getLogger("uc.backend.worker")

ADVISORY_LOCK_KEY = 0x5543_5752
SLOW_LOCK_KEY = 0x5543_5753
PURGE_BATCH = 100

_last_og_sweep = 0.0


async def publish_scheduled(context: AppContext) -> None:
    """Publish charts whose scheduled publish time has passed.

    Args:
        context: App context.
    """
    batch = context.config.worker.cleanup_batch_size
    async with context.database.transaction() as connection:
        published = await charts_db.publish_due_charts(
            connection, batch, context.constants.charts.min_public_chart_seconds
        )
    if not published:
        return
    async with context.database.connection() as connection:
        rows = await charts_db.get_charts(connection, [chart_id for chart_id, _ in published])
    for chart_id, first in published:
        row = rows.get(chart_id)
        if row is None:
            continue
        chart_summary = present.discord_chart(row, context.storage)
        context.discord.visibility_changed(
            chart_summary, "scheduled", "PUBLIC", "scheduled publish"
        )
        if first:
            context.discord.first_publish(chart_summary)


async def send_release_notices(context: AppContext) -> None:
    """Tell followers about charts that came out or were scheduled, once the undo wait is over.

    Args:
        context: App context.
    """
    async with context.database.connection() as connection:
        due = await charts_db.list_due_release_notices(
            connection, context.config.worker.cleanup_batch_size
        )
    for chart_id in due:
        try:
            async with context.database.transaction() as connection:
                notice = await charts_db.claim_release_notice(connection, chart_id)
                if notice is None:
                    continue
                chart = await charts_db.get_chart(connection, chart_id)
                if chart is not None:
                    await notify.followed_release(connection, chart, notice.publish_at)
        except Exception:
            logger.exception("failed to notify followers of chart %s", chart_id)


async def purge_expired(context: AppContext) -> None:
    """Purge charts and accounts whose deletion grace period is over.

    Args:
        context: App context.
    """
    grace_days = context.constants.charts.deletion_grace_days
    async with context.database.connection() as connection:
        charts = await charts_db.list_charts_to_purge(connection, grace_days, PURGE_BATCH)
        accounts = await accounts_db.list_accounts_to_purge(connection, grace_days, PURGE_BATCH)
    for chart_id in charts:
        try:
            await purge.purge_chart(context, chart_id, grace_days)
        except Exception:
            logger.exception("failed to purge chart %s", chart_id)
    for sonolus_id in accounts:
        try:
            await purge.purge_account(context, sonolus_id, grace_days)
        except Exception:
            logger.exception("failed to purge account %s", sonolus_id)


async def clean_up(context: AppContext) -> None:
    """Delete one batch of expired sessions, logins, OAuth data and promotion rows.

    Args:
        context: App context.
    """
    batch = context.config.worker.cleanup_batch_size
    window = context.constants.promotions.view_window_hours
    async with context.database.connection() as connection:
        await sessions_db.delete_expired_sessions(connection, batch)
        await login_requests_db.delete_expired_login_requests(connection, batch)
        await oauth_db.delete_expired_codes(connection, batch)
        await oauth_db.delete_expired_tokens(connection, batch)
        await promotions_db.expire_stale_rows(connection, window, batch)
        await notifications_db.delete_expired_social(
            connection,
            context.constants.notifications.social_read_days,
            context.constants.notifications.social_unread_days,
            batch,
        )


async def delete_stale_og_images(context: AppContext) -> None:
    """Delete stored link preview images older than their maximum age, at most once per interval.

    Args:
        context: App context.
    """
    global _last_og_sweep
    constants = context.constants.og_images
    now = time.monotonic()
    if _last_og_sweep and now - _last_og_sweep < constants.cleanup_interval_seconds:
        return
    _last_og_sweep = now
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=constants.max_age_seconds)
    stale = await context.storage.list_keys_older_than(og_cache.STORAGE_PREFIX, cutoff)
    if stale:
        await context.storage.discard_keys(stale)


Step = Callable[[AppContext], Awaitable[None]]
STEPS: tuple[Step, ...] = (
    publish_scheduled,
    send_release_notices,
    purge_expired,
    clean_up,
    delete_stale_og_images,
)
SLOW_STEPS: tuple[Step, ...] = (
    recommendations.refresh_site_shares,
    recommendations.refresh_related,
)


async def run_cycle(context: AppContext, lock_key: int, steps: tuple[Step, ...]) -> None:
    """Run one worker cycle if no other worker holds its lock.

    Args:
        context: App context.
        lock_key: Advisory lock of the cycle.
        steps: Steps to run.
    """
    async with context.database.connection() as lock_connection:
        if not await lock_connection.fetchval("SELECT pg_try_advisory_lock($1)", lock_key):
            return
        try:
            for step in steps:
                try:
                    await step(context)
                except Exception:
                    logger.exception("worker step %s failed", step.__name__)
        finally:
            await lock_connection.fetchval("SELECT pg_advisory_unlock($1)", lock_key)


async def _loop(context: AppContext, lock_key: int, steps: tuple[Step, ...]) -> None:
    """Run one kind of worker cycle forever.

    Args:
        context: App context.
        lock_key: Advisory lock of the cycle.
        steps: Steps to run.
    """
    while True:
        try:
            await run_cycle(context, lock_key, steps)
        except Exception:
            logger.exception("worker cycle failed")
        await asyncio.sleep(context.config.worker.interval_seconds)


async def worker_loop(context: AppContext) -> None:
    """Run worker cycles forever, the slow recommendation jobs apart so they never hold up the rest.

    Args:
        context: App context.
    """
    await asyncio.gather(
        _loop(context, ADVISORY_LOCK_KEY, STEPS), _loop(context, SLOW_LOCK_KEY, SLOW_STEPS)
    )
