from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.database.core import Connection, fetch_all, fetch_one, fetch_value

ReportTarget = Literal["chart", "comment", "replay", "resource"]
ReportStatus = Literal["open", "resolved", "dismissed"]

REPORT_COLUMNS = """
    r.id, r.target_type, r.chart_id, r.comment_id, r.record_id, r.resource_id, r.reporter_id,
    reporter.sonolus_username AS reporter_username, reporter.sonolus_handle AS reporter_handle,
    r.reason, r.explanation, r.status, r.resolver_id,
    resolver.sonolus_username AS resolver_username, resolver.sonolus_handle AS resolver_handle,
    r.note, r.resolved_at, r.created_at
"""
REPORT_JOINS = """
    LEFT JOIN accounts reporter ON reporter.sonolus_id = r.reporter_id
    LEFT JOIN accounts resolver ON resolver.sonolus_id = r.resolver_id
"""


class ReportRow(BaseModel):
    """A report of a chart, a comment, a replay or a resource.

    Attributes:
        id: Report id.
        target_type: What was reported.
        chart_id: The chart, or the chart the comment or replay is on; None for resources.
        comment_id: Reported comment, None for other targets or once it is purged.
        record_id: Reported leaderboard record, None for other targets or once it is deleted.
        resource_id: Reported resource, None for other targets or once it is deleted.
        reporter_id: Reporting account, None once it is deleted.
        reporter_username: Reporter's Sonolus username.
        reporter_handle: Reporter's Sonolus handle.
        reason: Preset reason, None for replays.
        explanation: The reporter's own words.
        status: Open, resolved or dismissed.
        resolver_id: Staff member who closed it, None while open, for the admin key or once deleted.
        resolver_username: Resolver's Sonolus username.
        resolver_handle: Resolver's Sonolus handle.
        note: Staff note left when closing it.
        resolved_at: When it was closed.
        created_at: When it was sent.
    """

    id: int
    target_type: ReportTarget
    chart_id: str | None
    comment_id: int | None
    record_id: int | None
    resource_id: UUID | None
    reporter_id: str | None
    reporter_username: str | None
    reporter_handle: int | None
    reason: str | None
    explanation: str | None
    status: ReportStatus
    resolver_id: str | None
    resolver_username: str | None
    resolver_handle: int | None
    note: str | None
    resolved_at: datetime | None
    created_at: datetime


async def count_open_by(connection: Connection, reporter_id: str) -> int:
    """Count an account's open reports.

    Args:
        connection: Database connection.
        reporter_id: Reporting account.

    Returns:
        int: Open reports.
    """
    return int(
        await fetch_value(
            connection,
            "SELECT count(*) FROM reports WHERE reporter_id = $1 AND status = 'open'",
            reporter_id,
        )
    )


async def lock_reporter(connection: Connection, reporter_id: str) -> None:
    """Make the account's other report submissions wait for the transaction.

    Args:
        connection: Database connection inside a transaction.
        reporter_id: Reporting account.
    """
    await connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('report:' || $1::text, 0))", reporter_id
    )


async def has_open_report(
    connection: Connection,
    reporter_id: str,
    target_type: ReportTarget,
    chart_id: str,
    comment_id: int | None,
    record_id: int | None,
) -> bool:
    """Check whether the account already has an open report on a chart, comment or replay.

    Args:
        connection: Database connection.
        reporter_id: Reporting account.
        target_type: What is reported.
        chart_id: The chart, or the chart the comment or replay is on.
        comment_id: Reported comment.
        record_id: Reported leaderboard record.

    Returns:
        bool: Whether one is open.
    """
    return bool(
        await fetch_value(
            connection,
            """
            SELECT EXISTS (
                SELECT 1 FROM reports
                WHERE reporter_id = $1 AND status = 'open' AND target_type = $2 AND chart_id = $3
                    AND COALESCE(comment_id, 0) = COALESCE($4::bigint, 0)
                    AND COALESCE(record_id, 0) = COALESCE($5::bigint, 0)
            )
            """,
            reporter_id,
            target_type,
            chart_id,
            comment_id,
            record_id,
        )
    )


async def has_open_resource_report(
    connection: Connection, reporter_id: str, resource_id: UUID
) -> bool:
    """Check whether the account already has an open report on a resource.

    Args:
        connection: Database connection.
        reporter_id: Reporting account.
        resource_id: Reported resource.

    Returns:
        bool: Whether one is open.
    """
    return bool(
        await fetch_value(
            connection,
            """
            SELECT EXISTS (
                SELECT 1 FROM reports
                WHERE reporter_id = $1 AND status = 'open' AND resource_id = $2
            )
            """,
            reporter_id,
            resource_id,
        )
    )


async def create_report(
    connection: Connection,
    target_type: ReportTarget,
    chart_id: str,
    comment_id: int | None,
    record_id: int | None,
    reporter_id: str,
    reason: str | None,
    explanation: str | None,
) -> int | None:
    """Add a report, unless the reporter already has an open one on the same target.

    Args:
        connection: Database connection.
        target_type: What is reported.
        chart_id: The chart, or the chart the comment or replay is on.
        comment_id: Reported comment.
        record_id: Reported leaderboard record.
        reporter_id: Reporting account.
        reason: Preset reason.
        explanation: The reporter's own words.

    Returns:
        int | None: The new report's id, None when an open one already exists.
    """
    value = await fetch_value(
        connection,
        """
        INSERT INTO reports (
            target_type, chart_id, comment_id, record_id, reporter_id, reason, explanation
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (
            reporter_id, target_type, chart_id, (COALESCE(comment_id, 0)), (COALESCE(record_id, 0))
        ) WHERE status = 'open' AND (target_type = 'chart' OR comment_id IS NOT NULL OR record_id IS NOT NULL) DO NOTHING
        RETURNING id
        """,
        target_type,
        chart_id,
        comment_id,
        record_id,
        reporter_id,
        reason,
        explanation,
    )
    return None if value is None else int(value)


async def create_resource_report(
    connection: Connection,
    resource_id: UUID,
    reporter_id: str,
    reason: str,
    explanation: str | None,
) -> int | None:
    """Add a report of a resource, unless the reporter already has an open one on it.

    Args:
        connection: Database connection.
        resource_id: Reported resource.
        reporter_id: Reporting account.
        reason: Preset reason.
        explanation: The reporter's own words.

    Returns:
        int | None: The new report's id, None when an open one already exists.
    """
    value = await fetch_value(
        connection,
        """
        INSERT INTO reports (target_type, resource_id, reporter_id, reason, explanation)
        VALUES ('resource', $1, $2, $3, $4)
        ON CONFLICT (reporter_id, resource_id) WHERE status = 'open' AND resource_id IS NOT NULL
        DO NOTHING
        RETURNING id
        """,
        resource_id,
        reporter_id,
        reason,
        explanation,
    )
    return None if value is None else int(value)


async def get_report(connection: Connection, report_id: int) -> ReportRow | None:
    """Fetch one report.

    Args:
        connection: Database connection.
        report_id: Report id.

    Returns:
        ReportRow | None: The report, None when it doesn't exist.
    """
    return await fetch_one(
        connection,
        ReportRow,
        f"SELECT {REPORT_COLUMNS} FROM reports r {REPORT_JOINS} WHERE r.id = $1",
        report_id,
    )


async def list_reports(
    connection: Connection,
    status: ReportStatus,
    target_type: ReportTarget | None,
    page: int,
    page_size: int,
) -> tuple[list[ReportRow], int]:
    """List reports in one status, open ones oldest first and closed ones newest first.

    Args:
        connection: Database connection.
        status: Status to list.
        target_type: Only reports of this target, None for every target.
        page: Zero-based page.
        page_size: Reports per page.

    Returns:
        tuple[list[ReportRow], int]: The page and the total count.
    """
    where = "r.status = $1 AND ($2::text IS NULL OR r.target_type = $2)"
    order = "r.created_at, r.id" if status == "open" else "r.resolved_at DESC, r.id DESC"
    rows = await fetch_all(
        connection,
        ReportRow,
        f"""
        SELECT {REPORT_COLUMNS} FROM reports r {REPORT_JOINS}
        WHERE {where} ORDER BY {order} LIMIT $3 OFFSET $4
        """,
        status,
        target_type,
        page_size,
        page * page_size,
    )
    total = await fetch_value(
        connection, f"SELECT count(*) FROM reports r WHERE {where}", status, target_type
    )
    return rows, int(total)


async def list_chart_reports(connection: Connection, chart_id: str) -> list[ReportRow]:
    """List the reports about a chart itself, newest first.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        list[ReportRow]: The reports.
    """
    return await fetch_all(
        connection,
        ReportRow,
        f"""
        SELECT {REPORT_COLUMNS} FROM reports r {REPORT_JOINS}
        WHERE r.chart_id = $1 AND r.target_type = 'chart' ORDER BY r.created_at DESC, r.id DESC
        """,
        chart_id,
    )


async def close_report(
    connection: Connection,
    report_id: int,
    status: Literal["resolved", "dismissed"],
    resolver_id: str | None,
    note: str | None,
) -> bool:
    """Close an open report.

    Args:
        connection: Database connection.
        report_id: Report id.
        status: Resolved or dismissed.
        resolver_id: Staff member closing it, None for the admin key.
        note: Staff note.

    Returns:
        bool: False when the report doesn't exist or is already closed.
    """
    value = await fetch_value(
        connection,
        """
        UPDATE reports
        SET status = $2, resolver_id = $3, note = $4, resolved_at = CURRENT_TIMESTAMP
        WHERE id = $1 AND status = 'open'
        RETURNING id
        """,
        report_id,
        status,
        resolver_id,
        note,
    )
    return value is not None
