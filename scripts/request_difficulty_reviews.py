import argparse
import asyncio

from app.database import reviews as reviews_db
from scripts._common import add_config_argument, connect, read_config

PROGRESS_EVERY = 500
SHOWN_ROWS = 20

# a chart already sent back this way isn't sent back again by a rerun
CHARTS_QUERY = f"""
    SELECT c.id FROM charts c
    JOIN accounts a ON a.sonolus_id = c.author
    LEFT JOIN chart_revisions r ON r.chart_id = c.id AND r.revision = c.revision
    WHERE c.status = 'PUBLIC' AND c.deleted_at IS NULL AND a.deleted_at IS NULL
        AND c.difficulty IS NULL
        AND COALESCE(r.changes, '{{}}'::text[]) <> ARRAY['{reviews_db.NEEDS_REVIEW}']::text[]
    ORDER BY c.created_at, c.id
"""

STILL_MISSING = """
    SELECT 1 FROM charts
    WHERE id = $1 AND status = 'PUBLIC' AND deleted_at IS NULL AND difficulty IS NULL
    FOR UPDATE
"""


async def run(args: argparse.Namespace) -> None:
    """Send every public chart without a difficulty back to the review queue.

    Args:
        args: Parsed command line.
    """
    config = read_config(args.config)
    connection = await connect(config.database)
    try:
        chart_ids = [record["id"] for record in await connection.fetch(CHARTS_QUERY)]
        print(f"{len(chart_ids)} public chart(s) without a difficulty to send back to review:")
        for chart_id in chart_ids[:SHOWN_ROWS]:
            print(f"  {chart_id}")
        if len(chart_ids) > SHOWN_ROWS:
            print(f"  ...and {len(chart_ids) - SHOWN_ROWS} more")
        if not args.apply:
            print("Dry run, nothing changed. Re-run with --apply.")
            return
        sent = 0
        for done, chart_id in enumerate(chart_ids, 1):
            # the chart can have been given a difficulty, hidden or deleted since the list was read
            async with connection.transaction():
                if await connection.fetchval(STILL_MISSING, chart_id):
                    await reviews_db.request_review(connection, chart_id, None, True)
                    sent += 1
            if done % PROGRESS_EVERY == 0:
                print(f"  {done}/{len(chart_ids)}", flush=True)
        print(
            f"Sent {sent} chart(s) back to review as the admin key, "
            f"{len(chart_ids) - sent} changed meanwhile and were left alone."
        )
    finally:
        await connection.close()


def main() -> None:
    """Parse the command line and request the reviews."""
    parser = argparse.ArgumentParser(
        description=(
            "Give every public chart without a difficulty a new revision marked as needing review, "
            "so it shows up in the review queue again. Logged as the admin key. Dry run by default."
        )
    )
    add_config_argument(parser)
    parser.add_argument("--apply", action="store_true", help="add the revisions and log them")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
