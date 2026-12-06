from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from app.auth.principal import Principal, auth
from app.context import AppContext, get_context
from app.database import charts as charts_db
from app.database import collaborators as collaborators_db
from app.database import spotlight as spotlight_db
from app.database.core import Connection
from app.errors import conflict, forbidden, not_found
from app.models import present, schemas
from app.services import notify, staff_log
from app.services.chart_access import ChartAccess, listable, load_chart

router = APIRouter(prefix="/v1", tags=["spotlight"])


async def _locked_tier(connection: Connection, chart_id: str) -> int:
    """Lock a chart's row and read its current staff tier.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.

    Returns:
        int: The tier.
    """
    tier = await charts_db.lock_chart_tier(connection, chart_id)
    if tier is None:
        raise not_found("error.chart.not_found")
    return tier


def _nominations(rows: list[spotlight_db.NominationRow]) -> list[schemas.SpotlightNomination]:
    """Present nominations.

    Args:
        rows: Stored nominations.

    Returns:
        list[schemas.SpotlightNomination]: The nominations.
    """
    return [
        schemas.SpotlightNomination(
            nominator=schemas.AccountSummary(
                id=row.nominator_id, handle=row.nominator_handle, username=row.nominator_username
            ),
            created_at=row.created_at,
        )
        for row in rows
    ]


def _require_not_own(access: ChartAccess) -> None:
    """Reject nominating a chart the caller owns or collaborates on.

    Args:
        access: The chart and the caller's access to it.
    """
    if access.is_owner or access.chart_permissions:
        raise forbidden("error.chart.own_nomination")


@router.get("/charts/{chart_id}/spotlight", response_model=schemas.ChartSpotlight)
async def chart_spotlight(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
) -> schemas.ChartSpotlight:
    """List a chart's Spotlight nominations and removal nominations.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The caller.

    Returns:
        schemas.ChartSpotlight: Nominations so far and how many it takes.
    """
    principal.require_permission("chart.tier")
    async with context.database.connection() as connection:
        access = await load_chart(connection, principal, chart_id)
        nominations = await spotlight_db.list_nominations(connection, chart_id, False)
        removals = await spotlight_db.list_nominations(connection, chart_id, True)
    viewer = principal.sonolus_id
    return schemas.ChartSpotlight(
        needed=context.constants.charts.spotlight_nominations,
        own=access.is_owner or bool(access.chart_permissions),
        nominations=_nominations(nominations),
        removal_nominations=_nominations(removals),
        nominated=any(row.nominator_id == viewer for row in nominations),
        removal_nominated=any(row.nominator_id == viewer for row in removals),
    )


@router.put("/charts/{chart_id}/spotlight", status_code=204)
async def nominate_spotlight(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Nominate a public chart for Spotlight; enough nominations make it a Spotlight Chart.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The nominating staff member.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("chart.tier")
    nominator = principal.require_account()
    needed = context.constants.charts.spotlight_nominations
    became = False
    async with context.database.transaction() as connection:
        access = await load_chart(connection, principal, chart_id)
        # whether it's still public is read under the same lock the tier changes under
        state = await charts_db.lock_spotlight_state(connection, chart_id)
        if state is None:
            raise not_found("error.chart.not_found")
        tier, public = state
        if not public:
            raise conflict("error.chart.not_public")
        _require_not_own(access)
        if tier >= charts_db.SPOTLIGHT_TIER:
            raise conflict("error.chart.already_spotlight")
        if not await spotlight_db.add_nomination(connection, chart_id, nominator.sonolus_id, False):
            return Response(status_code=204)
        await staff_log.record(
            context, connection, principal, "spotlight_nominate", "chart", chart_id, None, None
        )
        nominations = await spotlight_db.count_nominations(connection, chart_id, False)
        if nominations >= needed:
            await charts_db.set_chart_tier(connection, chart_id, charts_db.SPOTLIGHT_TIER)
            await staff_log.record(
                context,
                connection,
                principal,
                "chart_tier",
                "chart",
                chart_id,
                str(tier),
                str(charts_db.SPOTLIGHT_TIER),
            )
            if tier == 0:
                await notify.send(
                    connection,
                    principal.sonolus_id,
                    access.chart.author,
                    "staff_pick",
                    {"chart": access.chart.title, "chart_id": chart_id},
                )
            became = True
    if nominations == 1:
        context.discord.nomination(present.discord_chart(access.chart, context.storage), False)
    if became:
        context.discord.spotlight(present.discord_chart(access.chart, context.storage))
    return Response(status_code=204)


@router.delete("/charts/{chart_id}/spotlight", status_code=204)
async def withdraw_spotlight(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Withdraw your Spotlight nomination, while the chart isn't a Spotlight Chart yet.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The nominating staff member.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("chart.tier")
    nominator = principal.require_account()
    async with context.database.transaction() as connection:
        await load_chart(connection, principal, chart_id)
        if await _locked_tier(connection, chart_id) >= charts_db.SPOTLIGHT_TIER:
            raise conflict("error.chart.already_spotlight")
        if await spotlight_db.remove_nomination(connection, chart_id, nominator.sonolus_id, False):
            await staff_log.record(
                context, connection, principal, "spotlight_withdraw", "chart", chart_id, None, None
            )
    return Response(status_code=204)


@router.put("/charts/{chart_id}/spotlight/removal", status_code=204)
async def nominate_removal(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Nominate a Spotlight Chart for removal; enough nominations make it a Staff Pick again.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The nominating staff member.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("chart.tier")
    nominator = principal.require_account()
    needed = context.constants.charts.spotlight_nominations
    async with context.database.transaction() as connection:
        access = await load_chart(connection, principal, chart_id)
        _require_not_own(access)
        tier = await _locked_tier(connection, chart_id)
        if tier < charts_db.SPOTLIGHT_TIER:
            raise conflict("error.chart.not_spotlight")
        if not await spotlight_db.add_nomination(connection, chart_id, nominator.sonolus_id, True):
            return Response(status_code=204)
        await staff_log.record(
            context,
            connection,
            principal,
            "spotlight_removal_nominate",
            "chart",
            chart_id,
            None,
            None,
        )
        nominations = await spotlight_db.count_nominations(connection, chart_id, True)
        if nominations >= needed:
            await charts_db.set_chart_tier(connection, chart_id, charts_db.STAFF_PICK_TIER)
            await spotlight_db.clear_nominations(connection, chart_id)
            await staff_log.record(
                context,
                connection,
                principal,
                "chart_tier",
                "chart",
                chart_id,
                str(tier),
                str(charts_db.STAFF_PICK_TIER),
            )
    if nominations == 1:
        context.discord.nomination(present.discord_chart(access.chart, context.storage), True)
    return Response(status_code=204)


@router.delete("/charts/{chart_id}/spotlight/removal", status_code=204)
async def withdraw_removal(
    chart_id: str,
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(account=True, oauth=False, banned=False))],
) -> Response:
    """Withdraw your removal nomination, while the chart is still a Spotlight Chart.

    Args:
        chart_id: Chart id.
        context: App context.
        principal: The nominating staff member.

    Returns:
        Response: Empty response.
    """
    principal.require_permission("chart.tier")
    nominator = principal.require_account()
    async with context.database.transaction() as connection:
        await load_chart(connection, principal, chart_id)
        if await _locked_tier(connection, chart_id) < charts_db.SPOTLIGHT_TIER:
            raise conflict("error.chart.not_spotlight")
        if await spotlight_db.remove_nomination(connection, chart_id, nominator.sonolus_id, True):
            await staff_log.record(
                context,
                connection,
                principal,
                "spotlight_removal_withdraw",
                "chart",
                chart_id,
                None,
                None,
            )
    return Response(status_code=204)


@router.get("/staff/spotlight", response_model=schemas.Page[schemas.NominatedChart])
async def spotlight_queue(
    context: Annotated[AppContext, Depends(get_context)],
    principal: Annotated[Principal, Depends(auth(oauth=False))],
    removal: bool = False,
    page: Annotated[int, Query(ge=0, le=1000000)] = 0,
) -> schemas.Page[schemas.NominatedChart]:
    """List charts waiting for enough nominations, most nominated first.

    Args:
        context: App context.
        principal: The caller.
        removal: List Spotlight Charts nominated for removal instead.
        page: Zero-based page.

    Returns:
        schemas.Page[schemas.NominatedChart]: The page.
    """
    principal.require_permission("chart.tier")
    page_size = context.constants.charts.page_size
    needed = context.constants.charts.spotlight_nominations
    viewer = principal.sonolus_id
    async with context.database.connection() as connection:
        rows, total = await spotlight_db.list_nominated_charts(
            connection,
            removal,
            page,
            page_size,
            viewer,
            principal.has_permission("chart.view_hidden"),
        )
        ids = [row.chart_id for row in rows]
        charts = await charts_db.get_charts(connection, ids)
        mine = (
            await spotlight_db.nominated_by(connection, ids, viewer, removal) if viewer else set()
        )
        collaborating = (
            await collaborators_db.collaborating_on(connection, viewer, ids) if viewer else set()
        )
    return schemas.Page[schemas.NominatedChart](
        items=[
            schemas.NominatedChart(
                chart=present.chart(charts[row.chart_id], context.storage),
                nominations=row.nominations,
                needed=needed,
                nominated=row.chart_id in mine,
                own=charts[row.chart_id].author == viewer or row.chart_id in collaborating,
                latest=row.latest,
            )
            for row in rows
            if row.chart_id in charts and listable(principal, charts[row.chart_id])
        ],
        page=page,
        page_count=present.page_count(total, page_size),
    )
