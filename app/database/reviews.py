from datetime import datetime

from pydantic import BaseModel

from app.database.core import Connection, fetch_all, fetch_one, fetch_value


class ReviewRow(BaseModel):
    """A reviewer's review of one chart revision.

    Attributes:
        revision: Reviewed revision.
        reviewer_id: Reviewer's Sonolus id.
        reviewer_handle: Reviewer's Sonolus handle.
        reviewer_username: Reviewer's Sonolus username.
        note: The reviewer's note, None without one.
        created_at: When the review was added or last replaced.
    """

    revision: int
    reviewer_id: str
    reviewer_handle: int
    reviewer_username: str
    note: str | None
    created_at: datetime


class RevisionRow(BaseModel):
    """One revision of a chart.

    Attributes:
        revision: Revision number, from 1 at upload.
        changes: What changed since the previous revision; empty for the upload.
        created_at: When the revision started.
    """

    revision: int
    changes: list[str]
    created_at: datetime


class SavedReview(BaseModel):
    """The outcome of saving a review.

    Attributes:
        revision: The revision reviewed, the chart's current one.
        added: True when the reviewer hadn't reviewed this revision before.
    """

    revision: int
    added: bool


async def add_revision(connection: Connection, chart_id: str, changes: list[str]) -> int:
    """Start a new revision of a chart, which sends it back to the review queue.

    Args:
        connection: Database connection, ideally the transaction making the changes.
        chart_id: Chart id.
        changes: What changed.

    Returns:
        int: The new revision number.
    """
    return int(
        await fetch_value(
            connection,
            """
            WITH bumped AS (
                UPDATE charts SET revision = revision + 1 WHERE id = $1 RETURNING revision
            )
            INSERT INTO chart_revisions (chart_id, revision, changes)
            SELECT $1, revision, $2::text[] FROM bumped
            RETURNING revision
            """,
            chart_id,
            changes,
        )
    )


async def add_first_revision(connection: Connection, chart_id: str) -> None:
    """Record revision 1 of a newly uploaded chart.

    Args:
        connection: Database connection, ideally the transaction creating the chart.
        chart_id: Chart id.
    """
    await connection.execute(
        "INSERT INTO chart_revisions (chart_id, revision) VALUES ($1, 1)", chart_id
    )


async def save_review(
    connection: Connection, chart_id: str, reviewer_id: str, note: str | None
) -> SavedReview:
    """Review a chart's current revision, or replace the reviewer's earlier note on it.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        reviewer_id: Reviewer's Sonolus id.
        note: The reviewer's note, None without one.

    Returns:
        SavedReview: The revision reviewed and whether the review is new.
    """
    row = await fetch_one(
        connection,
        SavedReview,
        """
        INSERT INTO chart_reviews (chart_id, revision, reviewer_id, note)
        SELECT id, revision, $2, $3 FROM charts WHERE id = $1
        ON CONFLICT (chart_id, revision, reviewer_id)
        DO UPDATE SET note = EXCLUDED.note, created_at = CURRENT_TIMESTAMP
        RETURNING revision, xmax = 0 AS added
        """,
        chart_id,
        reviewer_id,
        note,
    )
    assert row is not None
    return row


async def delete_review(connection: Connection, chart_id: str, reviewer_id: str) -> int | None:
    """Remove a reviewer's review of a chart's current revision.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        reviewer_id: Reviewer's Sonolus id.

    Returns:
        int | None: The revision the review was removed from, None when there was none.
    """
    removed = await fetch_value(
        connection,
        """
        DELETE FROM chart_reviews cr USING charts c
        WHERE cr.chart_id = $1 AND cr.reviewer_id = $2
          AND c.id = cr.chart_id AND cr.revision = c.revision
        RETURNING cr.revision
        """,
        chart_id,
        reviewer_id,
    )
    return None if removed is None else int(removed)


async def count_reviews(connection: Connection, chart_id: str, revision: int) -> int:
    """Count the reviews of one chart revision.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        revision: Revision number.

    Returns:
        int: The number of reviews.
    """
    return int(
        await fetch_value(
            connection,
            "SELECT count(*) FROM chart_reviews WHERE chart_id = $1 AND revision = $2",
            chart_id,
            revision,
        )
    )


async def list_revisions(connection: Connection, chart_id: str) -> list[RevisionRow]:
    """List a chart's revisions, newest first.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        list[RevisionRow]: The revisions.
    """
    return await fetch_all(
        connection,
        RevisionRow,
        """
        SELECT revision, changes, created_at FROM chart_revisions
        WHERE chart_id = $1 ORDER BY revision DESC
        """,
        chart_id,
    )


async def list_reviews(connection: Connection, chart_id: str) -> list[ReviewRow]:
    """List every review of a chart, oldest first within each revision.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        list[ReviewRow]: The reviews.
    """
    return await fetch_all(
        connection,
        ReviewRow,
        """
        SELECT cr.revision, cr.reviewer_id, a.sonolus_handle AS reviewer_handle,
            a.sonolus_username AS reviewer_username, cr.note, cr.created_at
        FROM chart_reviews cr
        JOIN accounts a ON a.sonolus_id = cr.reviewer_id
        WHERE cr.chart_id = $1
        ORDER BY cr.revision DESC, cr.created_at, cr.reviewer_id
        """,
        chart_id,
    )
