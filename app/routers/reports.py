from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response

from app.auth.principal import Principal, auth
from app.context import AppContext, get_context
from app.database import accounts as accounts_db
from app.database import charts as charts_db
from app.database import comments as comments_db
from app.database import leaderboards as leaderboards_db
from app.database import reports as reports_db
from app.database import resources as resources_db
from app.database.core import Connection, after_commit
from app.errors import bad_request, conflict, forbidden, not_found
from app.models import present, schemas
from app.resource_kinds import ResourceKind
from app.services import account_tags, notify, staff_log
from app.services.chart_access import ChartAccess, listable, load_chart

router = APIRouter(prefix="/v1", tags=["reports"])


class ReportBody(schemas.Schema):
    """A new report.

    Attributes:
        reason: Preset reason; required for charts and comments, not taken for replays.
        explanation: The reporter's own words; required for replays, optional otherwise.
    """

    reason: str | None = None
    explanation: str | None = None


class CloseReportBody(schemas.Schema):
    """How staff close a report.

    Attributes:
        status: resolved when acted on, dismissed when not.
        note: Optional staff note.
    """

    status: Literal["resolved", "dismissed"]
    note: str | None = None


def _text(context: AppContext, value: str | None, field: str) -> str | None:
    """Trim optional text and enforce its length limit.

    Args:
        context: App context.
        value: Submitted text.
        field: Limit name.

    Returns:
        str | None: The trimmed text, None when blank.
    """
    text = value.strip() if value else ""
    limit = context.constants.text.max_lengths[field]
    if len(text) > limit:
        raise bad_request("error.text.too_long", field=field, limit=limit)
    return text or None


async def _report(
    context: AppContext,
    connection: Connection,
    principal: Principal,
    access: ChartAccess,
    target: reports_db.ReportTarget,
    target_label: str,
    body: ReportBody,
    reasons: list[str] | None,
    comment_id: int | None = None,
    record_id: int | None = None,
) -> None:
    """Check and store a report, then announce it.

    Args:
        context: App context.
        connection: Database connection inside a transaction.
        principal: The reporter.
        access: The chart the target is on.
        target: What is reported.
        target_label: How Discord names the target.
        body: The report.
        reasons: Reasons this target accepts, None for an explanation only.
        comment_id: Reported comment.
        record_id: Reported leaderboard record.
    """
    reporter = principal.require_account()
    explanation = _text(context, body.explanation, "report_explanation")
    if reasons is None:
        if body.reason is not None:
            raise bad_request("error.report.invalid_reason")
        if explanation is None:
            raise bad_request("error.report.explanation_required")
    elif body.reason not in reasons:
        raise bad_request("error.report.invalid_reason")
    await reports_db.lock_reporter(connection, reporter.sonolus_id)
    # a retry of a report that's still open does nothing, even at the limit
    if await reports_db.has_open_report(
        connection, reporter.sonolus_id, target, access.chart.id, comment_id, record_id
    ):
        return
    limit = context.constants.reports.max_open_per_account
    if await reports_db.count_open_by(connection, reporter.sonolus_id) >= limit:
        raise conflict("error.report.too_many", limit=limit)
    created = await reports_db.create_report(
        connection,
        target,
        access.chart.id,
        comment_id,
        record_id,
        reporter.sonolus_id,
        body.reason,
        explanation,
    )
    if created is not None:
        await notify.send(
            connection,
            None,
            reporter.sonolus_id,
            "report_sent",
            {"target": target, "chart": access.chart.title, "chart_id": access.chart.id},
        )
        chart = present.discord_chart(access.chart, context.storage)
        actor = staff_log.actor_label(principal)
        after_commit(
            lambda: context.discord.report(chart, target_label, body.reason, explanation, actor)
        )


@router.post("/resources/{kind}/{name}/report", status_code=204)
async def report_resource(
    kind: ResourceKind,
    name: str,
    body: ReportBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Report a community skin, particle or effect; reporting it again while open does nothing.

    Args:
        kind: Resource kind.
        name: Resource name.
        body: The report.
        context: App context.
        principal: The reporter.

    Returns:
        Response: Empty response.
    """
    reporter = principal.require_account()
    explanation = _text(context, body.explanation, "report_explanation")
    if body.reason not in context.constants.reports.resource_reasons:
        raise bad_request("error.report.invalid_reason")
    async with context.database.transaction() as connection:
        row = await resources_db.get_resource(connection, kind, name, lock=True)
        if row is None:
            raise not_found("error.resource.not_found", kind=kind, name=name)
        if row.official:
            raise bad_request("error.resource.official_only", kind=kind)
        if row.owner_id == reporter.sonolus_id:
            raise forbidden("error.report.own_target")
        await reports_db.lock_reporter(connection, reporter.sonolus_id)
        if await reports_db.has_open_resource_report(connection, reporter.sonolus_id, row.id):
            return Response(status_code=204)
        limit = context.constants.reports.max_open_per_account
        if await reports_db.count_open_by(connection, reporter.sonolus_id) >= limit:
            raise conflict("error.report.too_many", limit=limit)
        created = await reports_db.create_resource_report(
            connection, row.id, reporter.sonolus_id, body.reason, explanation
        )
        if created is not None:
            await notify.send(
                connection,
                None,
                reporter.sonolus_id,
                "report_sent",
                {"target": "resource", "resource": row.title},
            )
    if created is not None:
        context.discord.report_resource(
            kind,
            name,
            row.title,
            f"{row.owner_username}#{row.owner_handle}",
            body.reason,
            explanation,
            staff_log.actor_label(principal),
            present.resource(row, context.storage, row.version).thumbnail.url,
        )
    return Response(status_code=204)


@router.get("/reports/reasons", response_model=schemas.ReportReasons)
async def report_reasons(
    context: Annotated[AppContext, Depends(get_context)],
) -> schemas.ReportReasons:
    """List the preset reasons charts and comments can be reported for.

    Args:
        context: App context.

    Returns:
        schemas.ReportReasons: The reasons; clients name each one.
    """
    reports = context.constants.reports
    return schemas.ReportReasons(
        chart=reports.chart_reasons,
        comment=reports.comment_reasons,
        resource=reports.resource_reasons,
    )


@router.post("/charts/{chart_id}/report", status_code=204)
async def report_chart(
    chart_id: str,
    body: ReportBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Report a chart; reporting it again while the first report is open does nothing.

    Args:
        chart_id: Chart id.
        body: The report.
        context: App context.
        principal: The reporter.

    Returns:
        Response: Empty response.
    """
    async with context.database.transaction() as connection:
        access = await load_chart(connection, principal, chart_id)
        if access.is_owner or access.chart_permissions:
            raise forbidden("error.report.own_target")
        await _report(
            context,
            connection,
            principal,
            access,
            "chart",
            "chart",
            body,
            context.constants.reports.chart_reasons,
        )
    return Response(status_code=204)


@router.post("/charts/{chart_id}/comments/{comment_id}/report", status_code=204)
async def report_comment(
    chart_id: str,
    comment_id: int,
    body: ReportBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Report a comment; reporting it again while the first report is open does nothing.

    Args:
        chart_id: Chart id.
        comment_id: Comment id.
        body: The report.
        context: App context.
        principal: The reporter.

    Returns:
        Response: Empty response.
    """
    async with context.database.transaction() as connection:
        access = await load_chart(connection, principal, chart_id)
        row = await comments_db.get_comment(connection, chart_id, comment_id)
        if row is None or row.deleted_at is not None:
            raise not_found("error.comment.not_found")
        if row.commenter == principal.sonolus_id:
            raise forbidden("error.report.own_target")
        await _report(
            context,
            connection,
            principal,
            access,
            "comment",
            f"comment #{comment_id}",
            body,
            context.constants.reports.comment_reasons,
            comment_id=comment_id,
        )
    return Response(status_code=204)


@router.post("/charts/{chart_id}/leaderboards/{record_id}/report", status_code=204)
async def report_replay(
    chart_id: str,
    record_id: int,
    body: ReportBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Report a replay with an explanation; reporting it again while open does nothing.

    Args:
        chart_id: Chart id.
        record_id: Leaderboard record id.
        body: The report, an explanation only.
        context: App context.
        principal: The reporter.

    Returns:
        Response: Empty response.
    """
    async with context.database.transaction() as connection:
        access = await load_chart(connection, principal, chart_id)
        row = await leaderboards_db.get_record(connection, chart_id, record_id)
        if row is None:
            raise not_found("error.record.not_found")
        if row.submitter == principal.sonolus_id:
            raise forbidden("error.report.own_target")
        await _report(
            context,
            connection,
            principal,
            access,
            "replay",
            f"replay #{record_id} by {row.display_name}",
            body,
            None,
            record_id=record_id,
        )
    return Response(status_code=204)


def summary(
    account_id: str | None, username: str | None, handle: int | None
) -> schemas.AccountSummary | None:
    """Build an account reference from joined columns.

    Args:
        account_id: Account id.
        username: Sonolus username.
        handle: Sonolus handle.

    Returns:
        schemas.AccountSummary | None: The reference, None once the account is deleted.
    """
    if account_id is None or username is None or handle is None:
        return None
    return schemas.AccountSummary(id=account_id, handle=handle, username=username)


async def _present(
    context: AppContext, principal: Principal, rows: list[reports_db.ReportRow]
) -> list[schemas.Report]:
    """Attach each report's chart, comment or record.

    Args:
        context: App context.
        principal: The staff caller.
        rows: Report rows.

    Returns:
        list[schemas.Report]: The reports.
    """
    versions = context.constants.resources.versions.model_dump()
    async with context.database.connection() as connection:
        charts = await charts_db.get_charts(
            connection, list({row.chart_id for row in rows if row.chart_id is not None})
        )
        resources = {
            row.id: resource
            for row in rows
            if row.resource_id is not None
            and (resource := await resources_db.get_resource_by_id(connection, row.resource_id))
        }
        comments = {
            row.id: comment
            for row in rows
            if row.comment_id is not None
            and row.chart_id is not None
            and (comment := await comments_db.get_comment(connection, row.chart_id, row.comment_id))
        }
        records = {
            row.id: record
            for row in rows
            if row.record_id is not None
            and row.chart_id is not None
            and (
                record := await leaderboards_db.get_record(connection, row.chart_id, row.record_id)
            )
        }
        people = list(
            {comment.commenter for comment in comments.values() if comment.commenter}
            | {record.submitter for record in records.values()}
        )
        accounts = await accounts_db.get_accounts(connection, people)
        tags = await account_tags.load(connection, people, context.storage)
    out: list[schemas.Report] = []
    for row in rows:
        chart = charts.get(row.chart_id) if row.chart_id is not None else None
        comment = comments.get(row.id)
        record = records.get(row.id)
        resource = resources.get(row.id)
        out.append(
            schemas.Report(
                id=row.id,
                target_type=row.target_type,
                chart=(
                    present.chart(chart, context.storage, show_deleted=True)
                    if chart is not None and listable(principal, chart)
                    else None
                ),
                comment=(
                    present.comment(
                        comment, principal.sonolus_id, True, accounts, tags, context.storage
                    )
                    if comment is not None
                    else None
                ),
                record=(
                    present.record(record, context.storage, principal.sonolus_id, accounts, tags)
                    if record is not None
                    else None
                ),
                resource=(
                    present.resource(resource, context.storage, versions[resource.kind])
                    if resource is not None
                    else None
                ),
                reporter=summary(row.reporter_id, row.reporter_username, row.reporter_handle),
                reason=row.reason,
                explanation=row.explanation,
                status=row.status,
                resolver=summary(row.resolver_id, row.resolver_username, row.resolver_handle),
                note=row.note,
                resolved_at=row.resolved_at,
                created_at=row.created_at,
            )
        )
    return out


@router.get("/reports", response_model=schemas.Page[schemas.Report])
async def list_reports(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
    status: Literal["open", "resolved", "dismissed"] = "open",
    target_type: Literal["chart", "comment", "replay", "resource"] | None = None,
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
) -> schemas.Page[schemas.Report]:
    """List reports for staff: open ones oldest first, closed ones newest first.

    Args:
        context: App context.
        principal: The caller.
        status: Status to list.
        target_type: Only reports of this target.
        page: Zero-based page.

    Returns:
        schemas.Page[schemas.Report]: The page.
    """
    principal.require_permission("report.manage")
    page_size = context.constants.reports.page_size
    # the page and its count from one snapshot
    async with (
        context.database.connection() as connection,
        connection.transaction(isolation="repeatable_read", readonly=True),
    ):
        rows, total = await reports_db.list_reports(
            connection, status, target_type, page, page_size
        )
    return schemas.Page[schemas.Report](
        items=await _present(context, principal, rows),
        page=page,
        page_count=present.page_count(total, page_size),
    )


@router.get("/charts/{chart_id}/reports", response_model=list[schemas.Report])
async def list_chart_reports(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
) -> list[schemas.Report]:
    """List the reports about a chart itself, newest first, for its staff history.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        list[schemas.Report]: The reports.
    """
    principal.require_permission("report.manage")
    async with context.database.connection() as connection:
        await load_chart(connection, principal, chart_id)
        rows = await reports_db.list_chart_reports(connection, chart_id)
    return await _present(context, principal, rows)


@router.put("/reports/{report_id}", status_code=204)
async def close_report(
    report_id: int,
    body: CloseReportBody,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False, banned=False))],
) -> Response:
    """Resolve or dismiss an open report.

    Args:
        report_id: Report id.
        body: How to close it.
        context: App context.
        principal: The caller.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("report.manage")
    note = _text(context, body.note, "report_note")
    async with context.database.transaction() as connection:
        report = await reports_db.get_report(connection, report_id)
        if report is None:
            raise not_found("error.report.not_found")
        if not await reports_db.close_report(
            connection, report_id, body.status, principal.sonolus_id, note
        ):
            raise conflict("error.report.closed")
        template = "report_resolved" if body.status == "resolved" else "report_dismissed"
        if report.target_type == "resource":
            resource = (
                await resources_db.get_resource_by_id(connection, report.resource_id)
                if report.resource_id is not None
                else None
            )
            params = {"target": "resource", "resource": resource.title if resource else ""}
        else:
            chart = (
                await charts_db.get_chart(connection, report.chart_id) if report.chart_id else None
            )
            # a chart the reporter can't see any more keeps its current title to itself
            visible = chart is not None and chart.status != "PRIVATE" and not chart.hidden
            params = {
                "target": report.target_type,
                "chart": chart.title if chart and visible else "",
                "chart_id": report.chart_id,
            }
        await notify.send(connection, principal.sonolus_id, report.reporter_id, template, params)
        await staff_log.record(
            context,
            connection,
            principal,
            "report_resolve" if body.status == "resolved" else "report_dismiss",
            "report",
            str(report_id),
            None,
            note,
        )
    return Response(status_code=204)
