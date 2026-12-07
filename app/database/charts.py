import json
import random
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, field_validator

from app.auth.catalog import ALL_CHART_PERMISSIONS
from app.database import visibility_changes as visibility_changes_db
from app.difficulties import Difficulty

from app.tag_query import TagExpression
from app.tag_query import to_sql as tag_query_sql

from app.database.core import (
    Connection,
    QueryBuilder,
    fetch_all,
    fetch_one,
    fetch_value,
)

ChartStatus = Literal["PUBLIC", "UNLISTED", "PRIVATE"]
Ownership = Literal["all", "mine", "others"]
SortBy = Literal[
    "created_at",
    "published_at",
    "rating",
    "likes",
    "comments",
    "decaying_likes",
    "abc",
    "random",
]

FILE_COLUMNS = (
    "jacket_file_hash",
    "music_file_hash",
    "chart_file_hash",
    "preview_file_hash",
    "background_file_hash",
    "background_v1_file_hash",
    "background_v3_file_hash",
)

CHART_COLUMNS = """
    c.id,
    c.author,
    c.storage_owner,
    a.sonolus_handle AS author_handle,
    a.sonolus_username AS author_username,
    a.deleted_at AS account_deleted_at,
    c.chart_author AS charter,
    c.title,
    c.artists,
    c.description,
    c.tags,
    c.custom_tags,
    c.revision,
    c.difficulty,
    c.notice,
    c.rating,
    c.status::text AS status,
    c.chart_tier,
    c.like_count,
    c.comment_count,
    c.log_like_score,
    c.jacket_file_hash,
    c.music_file_hash,
    c.chart_file_hash,
    c.preview_file_hash,
    c.background_file_hash,
    c.background_v1_file_hash,
    c.background_v3_file_hash,
    c.created_at,
    c.updated_at,
    c.published_at,
    c.scheduled_publish,
    c.deleted_at,
    c.chart_seconds
"""

CREDITED_COLUMN = """
    COALESCE((
        SELECT jsonb_agg(
            jsonb_build_object('id', ca.sonolus_id, 'handle', ca.sonolus_handle, 'username', ca.sonolus_username)
            ORDER BY cc.added_at, cc.sonolus_id
        )
        FROM chart_collaborators cc
        JOIN accounts ca ON ca.sonolus_id = cc.sonolus_id
        WHERE cc.chart_id = c.id AND 'credit' = ANY (cc.permissions) AND ca.deleted_at IS NULL
    ), '[]'::jsonb) AS credited
"""

CUSTOM_TAGS_TEXT = "lower(array_to_string(c.custom_tags, ' '))"
OFFICIAL_TAGS_TEXT = "lower(array_to_string(c.tags, ' '))"

SORT_COLUMNS: dict[str, str] = {
    "created_at": "c.created_at",
    "published_at": "c.published_at",
    "rating": "c.rating",
    "likes": "c.like_count",
    "comments": "c.comment_count",
    "decaying_likes": "c.log_like_score",
    "abc": "c.title",
}


class CreditedAccount(BaseModel):
    """A collaborator credited on a chart.

    Attributes:
        id: Account id.
        handle: Sonolus handle.
        username: Sonolus display name.
    """

    id: str
    handle: int
    username: str


class ChartRow(BaseModel):
    """A chart with its owner's account details.

    Attributes:
        id: Chart id.
        author: Owner account id.
        storage_owner: Account whose storage prefix holds the chart's files: the uploader, which
            stays the same when ownership moves.
        author_handle: Owner's Sonolus handle.
        author_username: Owner's Sonolus display name.
        account_deleted_at: Time the owner's account was marked for deletion.
        charter: Free-text charter name.
        title: Title.
        artists: Artists.
        description: Description.
        tags: Official tags.
        custom_tags: The owner's own tags, searched like the description.
        revision: Current revision number, from 1 at upload.
        difficulty: Difficulty name, None when not chosen yet.
        notice: Moderator notice for the owner, until the chart goes public.
        rating: Difficulty rating.
        status: Visibility.
        chart_tier: Staff tier: 0 not picked, 1 staff pick, 2 Spotlight Chart.
        like_count: Likes.
        comment_count: Comments, including deleted ones.
        log_like_score: Time-decayed like score.
        jacket_file_hash: Jacket file hash.
        music_file_hash: Audio file hash.
        chart_file_hash: Level data file hash.
        preview_file_hash: Preview audio file hash.
        background_file_hash: Uploaded background file hash.
        background_v1_file_hash: Generated v1 background hash.
        background_v3_file_hash: Generated v3 background hash.
        created_at: Upload time.
        updated_at: Last update time.
        published_at: First publish time.
        scheduled_publish: Scheduled publish time.
        deleted_at: Time the chart was soft-deleted.
        chart_seconds: Time of the last note in seconds.
        liked: Whether the viewer liked the chart, when a viewer is known.
        credited: Collaborators credited on the chart, earliest first.
        member_permissions: The viewer's chart permissions, on lists of the viewer's own and shared
            charts only.
    """

    id: str
    author: str
    storage_owner: str
    author_handle: int
    author_username: str
    account_deleted_at: datetime | None = None
    charter: str
    title: str
    artists: str | None = None
    description: str | None = None
    tags: list[str] = []
    custom_tags: list[str] = []
    revision: int = 1
    difficulty: Difficulty | None = None
    notice: str | None = None
    rating: Decimal
    status: ChartStatus
    chart_tier: int = 0
    like_count: int = 0
    comment_count: int = 0
    log_like_score: float = 0.0
    jacket_file_hash: str
    music_file_hash: str
    chart_file_hash: str
    preview_file_hash: str | None = None
    background_file_hash: str | None = None
    background_v1_file_hash: str
    background_v3_file_hash: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    published_at: datetime | None = None
    scheduled_publish: datetime | None = None
    deleted_at: datetime | None = None
    chart_seconds: float
    liked: bool | None = None
    credited: list[CreditedAccount] = []
    member_permissions: list[str] | None = None

    @field_validator("credited", mode="before")
    @classmethod
    def _decode_credited(cls, value: object) -> object:
        """Decode the credited column, which arrives as JSON text.

        Args:
            value: Stored value.

        Returns:
            object: The decoded list.
        """
        return json.loads(value) if isinstance(value, str) else value

    @property
    def charter_full(self) -> str:
        """Charter name with the owner's handle.

        Returns:
            str: Text like ``name#1234``.
        """
        return f"{self.charter}#{self.author_handle}"

    @property
    def hidden(self) -> bool:
        """Whether the chart or its owner is pending deletion.

        Returns:
            bool: True when soft-deleted.
        """
        return self.deleted_at is not None or self.account_deleted_at is not None


@dataclass
class ChartFilters:
    """Chart listing filters.

    Attributes:
        status: Visibility to list, None for any (own charts only).
        owned_by: Only charts of this owner.
        member_id: Only charts this account owns or collaborates on, narrowed by ownership.
        ownership: With member_id: all, only owned (mine) or only shared with it (others).
        followee_ids: Only charts owned by, or crediting, one of these accounts.
        hidden_owners: Leave out charts of these owners, the viewer's blocked accounts.
        owner_handle: Only charts owned by, or crediting, the account with this handle.
        credited_account: Only charts crediting this account as a collaborator.
        chart_tiers: Only these staff tiers, empty for none, None for any.
        min_rating: Lowest rating level, inclusive.
        max_rating: Highest rating level, inclusive.
        tag_query: Official tag expression the charts must match.
        difficulty: Only charts of this difficulty.
        unreviewed: Only charts whose current revision no reviewer has reviewed yet.
        min_likes: Fewest likes.
        max_likes: Most likes.
        min_comments: Fewest comments.
        max_comments: Most comments.
        liked_by: Only charts this account liked.
        commented_by: Only charts this account commented on.
        title_includes: Title substring.
        description_includes: Substring of the description or the custom tags.
        artists_includes: Artists substring.
        author_includes: Substring of the owner's ``charter#handle`` or a credited collaborator's
            ``username#handle``.
        meta_includes: Substring of title, description, artists, any credit, any tag or the
            difficulty.
        sort_by: Sort key.
        sort_order: Sort direction.
    """

    status: ChartStatus | None = "PUBLIC"
    owned_by: str | None = None
    member_id: str | None = None
    ownership: Ownership = "all"
    followee_ids: list[str] | None = None
    hidden_owners: list[str] = field(default_factory=list)
    owner_handle: int | None = None
    credited_account: str | None = None
    chart_tiers: frozenset[int] | None = None
    min_rating: int | None = None
    max_rating: int | None = None
    tag_query: TagExpression | None = None
    difficulty: Difficulty | None = None
    unreviewed: bool = False
    min_likes: int | None = None
    max_likes: int | None = None
    min_comments: int | None = None
    max_comments: int | None = None
    liked_by: str | None = None
    commented_by: str | None = None
    title_includes: str | None = None
    description_includes: str | None = None
    artists_includes: str | None = None
    author_includes: str | None = None
    meta_includes: str | None = None
    sort_by: SortBy = "created_at"
    sort_order: Literal["desc", "asc"] = "desc"


COUNT_CACHE_SECONDS = 10.0
COUNT_CACHE_SIZE = 512

CountKey = tuple[str, tuple[Any, ...]]


class CountCache:
    """Short-lived per-worker cache of listing totals that don't depend on who is asking.

    Attributes:
        entries: Totals with their expiry time, least recently stored first.
    """

    def __init__(self) -> None:
        """Create an empty cache."""
        self.entries: OrderedDict[CountKey, tuple[float, int]] = OrderedDict()

    @staticmethod
    def key(sql: str, params: tuple[Any, ...]) -> CountKey:
        """Build a hashable cache key for a count query.

        Args:
            sql: Count query.
            params: Query parameters.

        Returns:
            CountKey: The key.
        """
        return sql, tuple(tuple(value) if isinstance(value, list) else value for value in params)

    def get(self, key: CountKey) -> int | None:
        """Look up a total that hasn't expired.

        Args:
            key: Cache key.

        Returns:
            int | None: The total, or None when missing or expired.
        """
        entry = self.entries.get(key)
        if entry is None:
            return None
        expires, total = entry
        if expires < time.monotonic():
            del self.entries[key]
            return None
        return total

    def put(self, key: CountKey, total: int) -> None:
        """Store a total, evicting the oldest entries past the size limit.

        Args:
            key: Cache key.
            total: The total.
        """
        self.entries[key] = (time.monotonic() + COUNT_CACHE_SECONDS, total)
        self.entries.move_to_end(key)
        while len(self.entries) > COUNT_CACHE_SIZE:
            self.entries.popitem(last=False)


_count_cache = CountCache()

RANDOM_CACHE_SECONDS = 5.0

RANDOM_FALLBACK_SIZE = 512

_random_pools: dict[frozenset[int] | None, tuple[float, list["ChartRow"]]] = {}
_random_fallbacks: OrderedDict[
    tuple[str, frozenset[int] | None], tuple[float, list["ChartRow"]]
] = OrderedDict()


STAFF_PICK_TIER = 1
SPOTLIGHT_TIER = 2


def tier_condition(query: QueryBuilder, tiers: frozenset[int]) -> str:
    """Filter by staff tier: 0 not picked, 1 staff pick, 2 Spotlight Chart.

    Args:
        query: Query to add the parameter to.
        tiers: Tiers to keep, none keeps nothing.

    Returns:
        str: The SQL condition.
    """
    if not tiers:
        return "false"
    return f"c.chart_tier = ANY({query.param(sorted(tiers))}::integer[])"


def like_pattern(text: str) -> str:
    """Build a case-insensitive LIKE pattern matching a literal substring.

    Args:
        text: Substring to find.

    Returns:
        str: Pattern with LIKE wildcards escaped.
    """
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _liked_join(query: QueryBuilder, viewer_id: str | None) -> tuple[str, str]:
    """Build the select column and join reporting whether the viewer liked a chart.

    Args:
        query: Builder receiving the viewer parameter.
        viewer_id: Viewer account id.

    Returns:
        tuple[str, str]: Extra select text and join text.
    """
    if viewer_id is None:
        return "", ""
    placeholder = query.param(viewer_id)
    return (
        ", (viewer_like.sonolus_id IS NOT NULL) AS liked",
        f" LEFT JOIN chart_likes viewer_like ON viewer_like.chart_id = c.id AND viewer_like.sonolus_id = {placeholder}",
    )


async def get_chart(
    connection: Connection, chart_id: str, viewer_id: str | None = None
) -> ChartRow | None:
    """Fetch a chart by id, including soft-deleted ones.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        viewer_id: Viewer whose like is reported.

    Returns:
        ChartRow | None: The chart, or None.
    """
    query = QueryBuilder([chart_id])
    liked_select, liked_join = _liked_join(query, viewer_id)
    return await fetch_one(
        connection,
        ChartRow,
        f"""
        SELECT {CHART_COLUMNS}, {CREDITED_COLUMN}{liked_select}
        FROM charts c
        JOIN accounts a ON a.sonolus_id = c.author{liked_join}
        WHERE c.id = $1
        """,
        *query.params,
    )


async def get_charts(connection: Connection, chart_ids: list[str]) -> dict[str, ChartRow]:
    """Fetch several charts by id.

    Args:
        connection: Database connection.
        chart_ids: Chart ids.

    Returns:
        dict[str, ChartRow]: Charts keyed by id.
    """
    if not chart_ids:
        return {}
    rows = await fetch_all(
        connection,
        ChartRow,
        f"""
        SELECT {CHART_COLUMNS}, {CREDITED_COLUMN}
        FROM charts c
        JOIN accounts a ON a.sonolus_id = c.author
        WHERE c.id = ANY($1::text[])
        """,
        list(set(chart_ids)),
    )
    return {row.id: row for row in rows}


async def attach_extras(
    connection: Connection, rows: list[ChartRow], member_id: str | None = None
) -> list[ChartRow]:
    """Fill in the credited collaborators of listed charts, and the member's chart permissions.

    Args:
        connection: Database connection.
        rows: Charts without their credits.
        member_id: Account whose chart permissions are added, None for none.

    Returns:
        list[ChartRow]: The charts with their extras, in the same order.
    """
    if not rows:
        return rows
    ids = [row.id for row in rows]
    records = await connection.fetch(
        """
        SELECT cc.chart_id,
               jsonb_agg(
                   jsonb_build_object('id', ca.sonolus_id, 'handle', ca.sonolus_handle, 'username', ca.sonolus_username)
                   ORDER BY cc.added_at, cc.sonolus_id
               ) FILTER (WHERE 'credit' = ANY (cc.permissions) AND ca.deleted_at IS NULL) AS credited,
               MAX(CASE WHEN cc.sonolus_id = $2 THEN array_to_string(cc.permissions, ',') END) AS member
        FROM chart_collaborators cc
        JOIN accounts ca ON ca.sonolus_id = cc.sonolus_id
        WHERE cc.chart_id = ANY($1::text[])
        GROUP BY cc.chart_id
        """,
        ids,
        member_id,
    )
    extras = {record["chart_id"]: record for record in records}
    result: list[ChartRow] = []
    for row in rows:
        record = extras.get(row.id)
        update: dict[str, Any] = {
            "credited": [
                CreditedAccount.model_validate(item)
                for item in (
                    json.loads(record["credited"]) if record and record["credited"] else []
                )
            ]
        }
        if member_id is not None:
            if row.author == member_id:
                update["member_permissions"] = sorted(ALL_CHART_PERMISSIONS)
            else:
                member = record["member"] if record else None
                update["member_permissions"] = sorted(member.split(",")) if member else []
        result.append(row.model_copy(update=update))
    return result


def _member_condition(query: QueryBuilder, member_id: str, ownership: Ownership) -> str:
    """Filter to charts an account owns or collaborates on.

    Args:
        query: Builder receiving the parameters.
        member_id: Account id.
        ownership: all, only owned (mine) or only shared with the account (others).

    Returns:
        str: The SQL condition.
    """
    member = query.param(member_id)
    owned = f"c.author = {member}"
    shared = f"c.id = ANY (ARRAY(SELECT mcc.chart_id FROM chart_collaborators mcc WHERE mcc.sonolus_id = {member}))"
    if ownership == "mine":
        return owned
    if ownership == "others":
        return shared
    return f"({owned} OR {shared})"


async def list_charts(
    connection: Connection,
    filters: ChartFilters,
    page: int,
    page_size: int,
    viewer_id: str | None = None,
) -> tuple[list[ChartRow], int]:
    """List charts matching filters, hiding soft-deleted charts and owners.

    Args:
        connection: Database connection.
        filters: Listing filters.
        page: Zero-based page.
        page_size: Charts per page.
        viewer_id: Viewer whose likes are reported.

    Returns:
        tuple[list[ChartRow], int]: The page and the total number of matches.
    """
    query = QueryBuilder()
    query.where("c.deleted_at IS NULL")
    query.where("a.deleted_at IS NULL")
    if filters.status is not None:
        query.where(f"c.status = {query.param(filters.status)}::chart_status")
    if filters.owned_by is not None:
        query.where(f"c.author = {query.param(filters.owned_by)}")
    elif filters.member_id is not None:
        query.where(_member_condition(query, filters.member_id, filters.ownership))
    elif filters.owner_handle is not None:
        handle = query.param(filters.owner_handle)
        query.where(
            f"""(
                c.author = ANY (ARRAY(
                    SELECT ha.sonolus_id FROM accounts ha WHERE ha.sonolus_handle = {handle}
                ))
                OR c.id = ANY (ARRAY(
                    SELECT hcc.chart_id FROM chart_collaborators hcc
                    JOIN accounts ha ON ha.sonolus_id = hcc.sonolus_id
                    WHERE ha.sonolus_handle = {handle} AND 'credit' = ANY (hcc.permissions)
                ))
            )"""
        )
    if filters.followee_ids is not None:
        followees = query.param(filters.followee_ids)
        query.where(
            f"""(
                c.author = ANY ({followees}::text[])
                OR c.id = ANY (ARRAY(
                    SELECT fcc.chart_id FROM chart_collaborators fcc
                    WHERE fcc.sonolus_id = ANY ({followees}::text[]) AND 'credit' = ANY (fcc.permissions)
                ))
            )"""
        )
    if filters.credited_account is not None:
        query.where(
            f"""EXISTS (
                SELECT 1 FROM chart_collaborators ccr
                WHERE ccr.chart_id = c.id AND ccr.sonolus_id = {query.param(filters.credited_account)}
                  AND 'credit' = ANY (ccr.permissions)
            )"""
        )
    if filters.chart_tiers is not None:
        query.where(tier_condition(query, filters.chart_tiers))
    if filters.min_rating is not None:
        query.where(f"c.rating >= {query.param(filters.min_rating)}")
    if filters.max_rating is not None:
        query.where(f"c.rating < {query.param(filters.max_rating + 1)}")
    if filters.difficulty is not None:
        query.where(f"c.difficulty = {query.param(filters.difficulty)}")
    if filters.tag_query is not None:
        query.where(tag_query_sql(filters.tag_query, query.param))
    if filters.unreviewed:
        query.where(
            "NOT EXISTS (SELECT 1 FROM chart_reviews cr "
            "WHERE cr.chart_id = c.id AND cr.revision = c.revision)"
        )
    if filters.min_likes is not None:
        query.where(f"c.like_count >= {query.param(filters.min_likes)}")
    if filters.max_likes is not None:
        query.where(f"c.like_count <= {query.param(filters.max_likes)}")
    if filters.min_comments is not None:
        query.where(f"c.comment_count >= {query.param(filters.min_comments)}")
    if filters.max_comments is not None:
        query.where(f"c.comment_count <= {query.param(filters.max_comments)}")
    if filters.liked_by is not None:
        query.where(
            f"EXISTS (SELECT 1 FROM chart_likes lb WHERE lb.chart_id = c.id AND lb.sonolus_id = {query.param(filters.liked_by)})"
        )
    if filters.commented_by is not None:
        query.where(
            f"EXISTS (SELECT 1 FROM comments cb WHERE cb.chart_id = c.id AND cb.commenter = {query.param(filters.commented_by)})"
        )
    text_filters = (
        (("lower(c.title)",), filters.title_includes),
        (("lower(c.description)", CUSTOM_TAGS_TEXT), filters.description_includes),
        (("lower(c.artists)",), filters.artists_includes),
        (("c.credit_search",), filters.author_includes),
    )
    for columns, value in text_filters:
        if value:
            placeholder = query.param(like_pattern(value))
            query.where(
                "("
                + " OR ".join(f"{column} LIKE {placeholder} ESCAPE '\\'" for column in columns)
                + ")"
            )
    if filters.meta_includes:
        placeholder = query.param(like_pattern(filters.meta_includes))
        query.where(
            "("
            + " OR ".join(
                f"{column} LIKE {placeholder} ESCAPE '\\'"
                for column in (
                    "lower(c.title)",
                    "lower(c.description)",
                    "c.credit_search",
                    "lower(c.artists)",
                    CUSTOM_TAGS_TEXT,
                    OFFICIAL_TAGS_TEXT,
                    "COALESCE(c.difficulty, '')",
                )
            )
            + ")"
        )
    if filters.sort_by == "published_at":
        query.where("c.published_at IS NOT NULL")
    personal = bool(
        filters.owned_by
        or filters.member_id
        or filters.followee_ids is not None
        or filters.liked_by
        or filters.commented_by
        or filters.credited_account
        or filters.unreviewed
    )
    shared_where = query.where_clause()
    shared_params = tuple(query.params)
    hidden: str | None = None
    if filters.hidden_owners:
        hidden = query.param(filters.hidden_owners)
        query.where(f"c.author NOT IN (SELECT unnest({hidden}::text[]))")
    where_clause = query.where_clause()
    count_params = tuple(query.params)
    liked_select, liked_join = _liked_join(query, viewer_id)

    direction = "DESC" if filters.sort_order == "desc" else "ASC"
    if filters.sort_by == "abc":
        direction = "ASC" if filters.sort_order == "desc" else "DESC"
    if filters.sort_by == "random":
        order = "RANDOM()"
    else:
        order = f"{SORT_COLUMNS[filters.sort_by]} {direction}, c.id {direction}"
    limit = query.param(page_size)
    offset = query.param(page * page_size)
    rows = await fetch_all(
        connection,
        ChartRow,
        f"""
        SELECT {CHART_COLUMNS}{liked_select}
        FROM charts c
        JOIN accounts a ON a.sonolus_id = c.author{liked_join}
        {where_clause}
        ORDER BY {order}
        LIMIT {limit} OFFSET {offset}
        """,
        *query.params,
    )
    rows = await attach_extras(connection, rows, filters.member_id)
    if 0 < len(rows) < page_size or (page == 0 and not rows):
        return rows, page * page_size + len(rows)
    if personal:
        total = await fetch_value(
            connection,
            f"SELECT COUNT(*) FROM charts c JOIN accounts a ON a.sonolus_id = c.author {where_clause}",
            *count_params,
        )
        return rows, int(total)
    count_sql = f"""
        SELECT COUNT(*) FROM charts c
        JOIN accounts a ON a.sonolus_id = c.author
        {shared_where}
        """
    cache_key = CountCache.key(count_sql, shared_params)
    total = _count_cache.get(cache_key)
    if total is None:
        total = int(await fetch_value(connection, count_sql, *shared_params))
        _count_cache.put(cache_key, total)
    if filters.hidden_owners:
        blocked_where = shared_where + f" AND c.author = ANY (${len(shared_params) + 1}::text[])"
        hidden_total = await fetch_value(
            connection,
            f"SELECT COUNT(*) FROM charts c JOIN accounts a ON a.sonolus_id = c.author {blocked_where}",
            *shared_params,
            filters.hidden_owners,
        )
        total = max(total - int(hidden_total), 0)
    return rows, total


async def _pick_random(
    connection: Connection,
    count: int,
    chart_tiers: frozenset[int] | None,
    hidden_owners: list[str],
) -> list[ChartRow]:
    """Pick random public charts straight from the database.

    Args:
        connection: Database connection.
        count: Charts to pick.
        chart_tiers: Only these staff tiers, empty for none, None for any.
        hidden_owners: Leave out charts of these owners.

    Returns:
        list[ChartRow]: The charts with their credits.
    """
    query = QueryBuilder()
    query.where("c.status = 'PUBLIC'")
    query.where("c.deleted_at IS NULL")
    query.where("a.deleted_at IS NULL")
    if chart_tiers is not None:
        query.where(tier_condition(query, chart_tiers))
    if hidden_owners:
        query.where(f"c.author NOT IN (SELECT unnest({query.param(hidden_owners)}::text[]))")
    limit = query.param(count)
    rows = await fetch_all(
        connection,
        ChartRow,
        f"""
        SELECT {CHART_COLUMNS}
        FROM charts c
        JOIN accounts a ON a.sonolus_id = c.author
        {query.where_clause()}
        ORDER BY RANDOM()
        LIMIT {limit}
        """,
        *query.params,
    )
    return await attach_extras(connection, rows)


async def random_charts(
    connection: Connection,
    count: int,
    pool_size: int,
    viewer_id: str | None,
    chart_tiers: frozenset[int] | None,
    hidden_owners: list[str],
) -> list[ChartRow]:
    """Pick random public charts from a pool each worker refreshes every few seconds.

    Viewers who block so many owners that the pool runs short get their own pick, kept for the
    same few seconds.

    Args:
        connection: Database connection.
        count: Charts to return.
        pool_size: Charts in each worker's pool.
        viewer_id: Viewer whose likes are reported.
        chart_tiers: Only these staff tiers, empty for none, None for any.
        hidden_owners: Leave out charts of these owners, the viewer's blocked accounts.

    Returns:
        list[ChartRow]: The charts.
    """
    now = time.monotonic()
    cached = _random_pools.get(chart_tiers)
    if cached is not None and cached[0] >= now:
        pool = cached[1]
    else:
        pool = await _pick_random(connection, pool_size, chart_tiers, [])
        _random_pools[chart_tiers] = (now + RANDOM_CACHE_SECONDS, pool)
    hidden = set(hidden_owners)
    available = [row for row in pool if row.author not in hidden]
    if len(available) < count and len(pool) >= pool_size and viewer_id is not None:
        key = (viewer_id, chart_tiers)
        fallback = _random_fallbacks.get(key)
        if fallback is not None and fallback[0] >= now:
            rows = [row for row in fallback[1] if row.author not in hidden]
        else:
            rows = await _pick_random(connection, count, chart_tiers, hidden_owners)
            _random_fallbacks[key] = (now + RANDOM_CACHE_SECONDS, rows)
            _random_fallbacks.move_to_end(key)
            while len(_random_fallbacks) > RANDOM_FALLBACK_SIZE:
                _random_fallbacks.popitem(last=False)
    else:
        rows = random.sample(available, min(count, len(available)))
    return await mark_liked(connection, rows, viewer_id)


async def mark_liked(
    connection: Connection, rows: list[ChartRow], viewer_id: str | None
) -> list[ChartRow]:
    """Report which charts a viewer liked.

    Args:
        connection: Database connection.
        rows: Charts.
        viewer_id: Viewer, None to leave the charts as they are.

    Returns:
        list[ChartRow]: The charts with liked set.
    """
    if viewer_id is None or not rows:
        return rows
    liked = {
        record["chart_id"]
        for record in await connection.fetch(
            "SELECT chart_id FROM chart_likes WHERE sonolus_id = $1 AND chart_id = ANY($2::text[])",
            viewer_id,
            [row.id for row in rows],
        )
    }
    return [row.model_copy(update={"liked": row.id in liked}) for row in rows]


async def create_chart(
    connection: Connection,
    values: dict[str, Any],
    status: Literal["PRIVATE", "UNLISTED"],
) -> None:
    """Insert a new private or unlisted chart.

    Args:
        connection: Database connection.
        values: Column values; must include id, author and every required column.
        status: Visibility.
    """
    columns = list(values)
    params = [values[column] for column in columns]
    placeholders = ", ".join(f"${index}" for index in range(1, len(columns) + 2))
    await connection.execute(
        f"""
        INSERT INTO charts ({", ".join(columns)}, status, created_at, updated_at)
        VALUES ({placeholders}::chart_status, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """,
        *params,
        status,
    )


async def update_chart(connection: Connection, chart_id: str, values: dict[str, Any]) -> None:
    """Update chart columns and bump updated_at.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        values: Column values to write.
    """
    if not values:
        return
    columns = list(values)
    assignments = ", ".join(f"{column} = ${index}" for index, column in enumerate(columns, start=2))
    await connection.execute(
        f"UPDATE charts SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = $1",
        chart_id,
        *(values[column] for column in columns),
    )


async def soft_delete(connection: Connection, chart_id: str) -> datetime | None:
    """Mark a chart deleted unless it already is.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        datetime | None: The deletion time, or None when the chart doesn't exist or already was deleted.
    """
    return await fetch_value(
        connection,
        """
        UPDATE charts SET deleted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
        WHERE id = $1 AND deleted_at IS NULL
        RETURNING deleted_at
        """,
        chart_id,
    )


async def restore(connection: Connection, chart_id: str) -> bool:
    """Clear a chart's soft-deletion.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        bool: Whether a deleted chart was restored.
    """
    restored = await fetch_value(
        connection,
        """
        UPDATE charts SET deleted_at = NULL, updated_at = CURRENT_TIMESTAMP
        WHERE id = $1 AND deleted_at IS NOT NULL
        RETURNING true
        """,
        chart_id,
    )
    return bool(restored)


async def hard_delete(
    connection: Connection, chart_id: str, grace_days: int | None = None
) -> tuple[bool, str | None]:
    """Delete a chart row and everything cascading from it.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        grace_days: Only delete a chart soft-deleted at least this many days ago, None to delete
            it regardless.

    Returns:
        tuple[bool, str | None]: Whether a row was deleted, and the account its files are stored
            under.
    """
    if grace_days is None:
        record = await connection.fetchrow(
            "DELETE FROM charts WHERE id = $1 RETURNING storage_owner", chart_id
        )
    else:
        record = await connection.fetchrow(
            """
            DELETE FROM charts
            WHERE id = $1 AND deleted_at IS NOT NULL
              AND deleted_at <= CURRENT_TIMESTAMP - make_interval(days => $2)
            RETURNING storage_owner
            """,
            chart_id,
            grace_days,
        )
    if record is None:
        return False, None
    return True, record["storage_owner"]


async def list_charts_to_purge(connection: Connection, grace_days: int, limit: int) -> list[str]:
    """List soft-deleted charts whose grace period is over.

    Args:
        connection: Database connection.
        grace_days: Grace period in days.
        limit: Most charts returned.

    Returns:
        list[str]: Chart ids.
    """
    records = await connection.fetch(
        """
        SELECT id FROM charts
        WHERE deleted_at IS NOT NULL AND deleted_at <= CURRENT_TIMESTAMP - make_interval(days => $1)
        ORDER BY deleted_at
        LIMIT $2
        """,
        grace_days,
        limit,
    )
    return [record["id"] for record in records]


async def lock_chart_tier(connection: Connection, chart_id: str) -> int | None:
    """Lock a chart's row until the transaction ends, reading its staff tier.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.

    Returns:
        int | None: The tier, or None when the chart doesn't exist.
    """
    value = await fetch_value(
        connection, "SELECT chart_tier FROM charts WHERE id = $1 FOR UPDATE", chart_id
    )
    return None if value is None else int(value)


async def lock_spotlight_state(connection: Connection, chart_id: str) -> tuple[int, bool] | None:
    """Lock a chart's row until the transaction ends, reading its tier and whether it's public.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.

    Returns:
        tuple[int, bool] | None: The tier and whether it's public and not deleted, None when the
            chart doesn't exist.
    """
    record = await connection.fetchrow(
        """
        SELECT chart_tier, status = 'PUBLIC' AND deleted_at IS NULL AS public
        FROM charts WHERE id = $1 FOR UPDATE
        """,
        chart_id,
    )
    return None if record is None else (int(record["chart_tier"]), bool(record["public"]))


async def set_chart_tier(connection: Connection, chart_id: str, tier: int) -> int | None:
    """Set a chart's staff tier.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        tier: New tier.

    Returns:
        int | None: The previous tier, or None when the chart doesn't exist.
    """
    return await fetch_value(
        connection,
        """
        UPDATE charts c SET chart_tier = $2, updated_at = CURRENT_TIMESTAMP
        FROM (SELECT id, chart_tier FROM charts WHERE id = $1 FOR UPDATE) previous
        WHERE c.id = previous.id
        RETURNING previous.chart_tier
        """,
        chart_id,
        tier,
    )


class GameplayFiles(BaseModel):
    """A chart's gameplay files and visibility.

    Attributes:
        chart_file_hash: Level data file hash.
        music_file_hash: Audio file hash.
        status: Visibility.
    """

    chart_file_hash: str
    music_file_hash: str
    status: ChartStatus


async def lock_gameplay(connection: Connection, chart_id: str) -> GameplayFiles | None:
    """Keep a chart from being edited until the transaction ends and read its gameplay files.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.

    Returns:
        GameplayFiles | None: The files and visibility, or None when the chart doesn't exist.
    """
    return await fetch_one(
        connection,
        GameplayFiles,
        """
        SELECT chart_file_hash, music_file_hash, status::text AS status
        FROM charts WHERE id = $1
        FOR SHARE
        """,
        chart_id,
    )


class StatusChange(BaseModel):
    """Result of a visibility change.

    Attributes:
        previous_status: Status before the change.
        status: Status after the change.
        first_publish: Whether the chart became public for the first time.
        previous_scheduled_publish: Scheduled publish time cleared by going public, if any.
    """

    previous_status: ChartStatus
    status: ChartStatus
    first_publish: bool
    previous_scheduled_publish: datetime | None


async def set_notice(connection: Connection, chart_id: str, notice: str | None) -> str | None:
    """Replace a chart's moderator notice.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.
        notice: New notice, None to clear it.

    Returns:
        str | None: The previous notice.
    """
    return await fetch_value(
        connection,
        """
        UPDATE charts c SET notice = $2
        FROM (SELECT id, notice FROM charts WHERE id = $1 FOR UPDATE) previous
        WHERE c.id = previous.id
        RETURNING previous.notice
        """,
        chart_id,
        notice,
    )


async def set_status(
    connection: Connection, chart_id: str, status: ChartStatus, notice_delay: float
) -> StatusChange | None:
    """Change a chart's visibility and keep leaderboards and promotions in sync.

    A change to a chart its followers haven't heard about yet (re)starts its release notice wait.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.
        status: New visibility.
        notice_delay: Seconds the release notice waits, so undoing the change cancels it.

    Returns:
        StatusChange | None: What changed, or None when the chart doesn't exist.
    """
    change = await fetch_one(
        connection,
        StatusChange,
        """
        WITH previous AS (
            SELECT status, published_at, scheduled_publish FROM charts WHERE id = $1 FOR UPDATE
        )
        UPDATE charts c
        SET status = $2::chart_status,
            updated_at = CURRENT_TIMESTAMP,
            published_at = CASE WHEN $2 = 'PUBLIC' AND c.published_at IS NULL THEN CURRENT_TIMESTAMP ELSE c.published_at END,
            scheduled_publish = CASE WHEN $2 = 'PUBLIC' THEN NULL ELSE c.scheduled_publish END,
            notice = CASE WHEN $2 = 'PUBLIC' THEN NULL ELSE c.notice END,
            release_notice_due = CASE
                WHEN NOT c.release_announced AND previous.status <> $2::chart_status
                    THEN CURRENT_TIMESTAMP + make_interval(secs => $3)
                ELSE c.release_notice_due
            END
        FROM previous
        WHERE c.id = $1
        RETURNING previous.status::text AS previous_status, c.status::text AS status,
                  (previous.published_at IS NULL AND c.published_at IS NOT NULL) AS first_publish,
                  CASE WHEN $2 = 'PUBLIC' THEN previous.scheduled_publish END
                      AS previous_scheduled_publish
        """,
        chart_id,
        status,
        notice_delay,
    )
    if change is None:
        return None
    await connection.execute(
        "UPDATE leaderboards SET public_chart = $2 WHERE chart_id = $1",
        chart_id,
        status == "PUBLIC",
    )
    if status != "PUBLIC":
        await connection.execute(
            """
            WITH cancelled AS (
                UPDATE promotions SET cancelled = true, ended_at = COALESCE(ended_at, CURRENT_TIMESTAMP)
                WHERE chart_id = $1 AND cancelled = false AND ended_at IS NULL
                RETURNING id
            )
            DELETE FROM promotion_views WHERE promotion_id IN (SELECT id FROM cancelled)
            """,
            chart_id,
        )
    return change


class PublishState(BaseModel):
    """What decides whether a chart may go public, read under a row lock.

    Attributes:
        status: Visibility.
        scheduled_publish: When the chart goes public, None when it isn't scheduled.
        chart_seconds: Time of the last note in seconds.
        difficulty: Difficulty name, None when not chosen yet.
        notice: Moderator notice the owner sees before making it public again.
    """

    status: ChartStatus
    scheduled_publish: datetime | None
    chart_seconds: float
    difficulty: Difficulty | None
    notice: str | None


async def lock_publish_state(connection: Connection, chart_id: str) -> PublishState | None:
    """Lock a chart's row until the transaction ends, reading what decides whether it may go public.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.

    Returns:
        PublishState | None: The locked state, or None when the chart doesn't exist.
    """
    return await fetch_one(
        connection,
        PublishState,
        """
        SELECT status::text AS status, scheduled_publish, chart_seconds, difficulty, notice
        FROM charts WHERE id = $1 FOR UPDATE
        """,
        chart_id,
    )


async def set_scheduled_publish(
    connection: Connection, chart_id: str, publish_at: datetime | None, notice_delay: float
) -> tuple[bool, datetime | None]:
    """Set or clear a chart's scheduled publish time.

    A change to a chart its followers haven't heard about yet (re)starts its release notice wait.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        publish_at: New publish time, or None to cancel.
        notice_delay: Seconds the release notice waits, so undoing the change cancels it.

    Returns:
        tuple[bool, datetime | None]: Whether the chart exists, and the previous publish time.
    """
    record = await connection.fetchrow(
        """
        UPDATE charts c
        SET scheduled_publish = $2,
            updated_at = CURRENT_TIMESTAMP,
            release_notice_due = CASE
                WHEN NOT c.release_announced AND previous.scheduled_publish IS DISTINCT FROM $2
                    THEN CURRENT_TIMESTAMP + make_interval(secs => $3)
                ELSE c.release_notice_due
            END
        FROM (SELECT id, scheduled_publish FROM charts WHERE id = $1 FOR UPDATE) previous
        WHERE c.id = previous.id
        RETURNING previous.scheduled_publish AS previous
        """,
        chart_id,
        publish_at,
        notice_delay,
    )
    if record is None:
        return False, None
    return True, record["previous"]


async def list_due_release_notices(connection: Connection, limit: int) -> list[str]:
    """List charts whose release notice wait is over, longest waiting first.

    Args:
        connection: Database connection.
        limit: Most charts listed.

    Returns:
        list[str]: Chart ids.
    """
    records = await connection.fetch(
        """
        SELECT id FROM charts WHERE release_notice_due <= CURRENT_TIMESTAMP
        ORDER BY release_notice_due LIMIT $1
        """,
        limit,
    )
    return [record["id"] for record in records]


class ReleaseNotice(BaseModel):
    """What a chart's followers are told once its release notice wait is over.

    Attributes:
        publish_at: Scheduled publish time when the chart was scheduled, None when it came out.
    """

    publish_at: datetime | None


async def claim_release_notice(connection: Connection, chart_id: str) -> ReleaseNotice | None:
    """Take a chart's due release notice, deciding from the chart as it is now what followers hear.

    Nothing is told when the change was undone, the chart or its owner is pending deletion, or
    followers already heard about it.

    Args:
        connection: Database connection inside a transaction.
        chart_id: Chart id.

    Returns:
        ReleaseNotice | None: The notice to send, or None.
    """
    record = await connection.fetchrow(
        """
        WITH due AS (
            SELECT c.id,
                   c.deleted_at IS NULL AND a.deleted_at IS NULL AND NOT c.release_announced
                       AS open,
                   c.status = 'PUBLIC' AS public,
                   CASE
                       WHEN c.status <> 'PUBLIC' AND NOT c.schedule_announced
                            AND c.scheduled_publish > CURRENT_TIMESTAMP
                           THEN c.scheduled_publish
                   END AS publish_at
            FROM charts c
            LEFT JOIN accounts a ON a.sonolus_id = c.author
            WHERE c.id = $1 AND c.release_notice_due <= CURRENT_TIMESTAMP
            FOR UPDATE OF c
        )
        UPDATE charts c
        SET release_notice_due = NULL,
            release_announced = c.release_announced OR (due.open AND due.public),
            schedule_announced = c.schedule_announced OR (due.open AND due.publish_at IS NOT NULL)
        FROM due
        WHERE c.id = due.id
        RETURNING due.open AND due.public AS published,
                  CASE WHEN due.open THEN due.publish_at END AS publish_at
        """,
        chart_id,
    )
    if record is None or not (record["published"] or record["publish_at"] is not None):
        return None
    return ReleaseNotice(publish_at=None if record["published"] else record["publish_at"])


async def publish_due_charts(
    connection: Connection, limit: int, min_seconds: float
) -> list[tuple[str, bool]]:
    """Publish charts whose scheduled time has passed, skipping ones too short or without a difficulty.

    Followers who haven't heard about a published chart yet are told on the next notice pass.

    Args:
        connection: Database connection inside a transaction.
        limit: Most charts published.
        min_seconds: Shortest chart allowed to go public.

    Returns:
        list[tuple[str, bool]]: Chart ids and whether each was published for the first time.
    """
    records = await connection.fetch(
        """
        WITH due AS (
            SELECT id, published_at, status, scheduled_publish FROM charts
            WHERE scheduled_publish IS NOT NULL
              AND scheduled_publish <= CURRENT_TIMESTAMP
              AND status <> 'PUBLIC'
              AND deleted_at IS NULL
              AND chart_seconds >= $2
              AND difficulty IS NOT NULL
            ORDER BY scheduled_publish
            LIMIT $1
            FOR UPDATE SKIP LOCKED
        )
        UPDATE charts c
        SET status = 'PUBLIC',
            scheduled_publish = NULL,
            notice = NULL,
            updated_at = CURRENT_TIMESTAMP,
            published_at = COALESCE(c.published_at, CURRENT_TIMESTAMP),
            release_notice_due = CASE
                WHEN c.release_announced THEN c.release_notice_due ELSE CURRENT_TIMESTAMP
            END
        FROM due
        WHERE c.id = due.id
        RETURNING c.id, (due.published_at IS NULL) AS first_publish,
            due.status::text AS previous_status, due.scheduled_publish
        """,
        limit,
        min_seconds,
    )
    published = [(record["id"], bool(record["first_publish"])) for record in records]
    await visibility_changes_db.record_scheduled_publishes(
        connection,
        [
            (record["id"], record["previous_status"], record["scheduled_publish"])
            for record in records
        ],
    )
    if published:
        await connection.execute(
            "UPDATE leaderboards SET public_chart = true WHERE chart_id = ANY($1::text[])",
            [chart_id for chart_id, _ in published],
        )
    return published


async def add_like(connection: Connection, chart_id: str, sonolus_id: str) -> bool:
    """Like a chart the account can see.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        sonolus_id: Liking account.

    Returns:
        bool: Whether the like is new.
    """
    added = await fetch_value(
        connection,
        """
        INSERT INTO chart_likes (chart_id, sonolus_id, created_at)
        SELECT $1, $2, CURRENT_TIMESTAMP
        WHERE EXISTS (
            SELECT 1 FROM charts
            WHERE id = $1 AND (status IN ('UNLISTED', 'PUBLIC') OR (status = 'PRIVATE' AND author = $2))
        )
        ON CONFLICT DO NOTHING
        RETURNING true
        """,
        chart_id,
        sonolus_id,
    )
    return bool(added)


async def remove_like(connection: Connection, chart_id: str, sonolus_id: str) -> None:
    """Remove a like from a chart the account can see.

    Args:
        connection: Database connection.
        chart_id: Chart id.
        sonolus_id: Account removing its like.
    """
    await connection.execute(
        """
        DELETE FROM chart_likes
        WHERE chart_id = $1 AND sonolus_id = $2
          AND EXISTS (
              SELECT 1 FROM charts
              WHERE id = $1 AND (status IN ('UNLISTED', 'PUBLIC') OR (status = 'PRIVATE' AND author = $2))
          )
        """,
        chart_id,
        sonolus_id,
    )


async def like_trend(connection: Connection, chart_id: str) -> list[int]:
    """Total likes at the end of each of the last 7 days, oldest first.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        list[int]: Seven running totals.
    """
    records = await connection.fetch(
        """
        WITH days AS (
            SELECT generate_series(CURRENT_DATE - INTERVAL '6 days', CURRENT_DATE, INTERVAL '1 day')::date AS day
        )
        SELECT d.day, COUNT(cl.chart_id) AS total
        FROM days d
        LEFT JOIN charts ch ON ch.id = $1 AND ch.status <> 'PRIVATE'
        LEFT JOIN chart_likes cl ON cl.chart_id = ch.id AND cl.created_at::date <= d.day
        GROUP BY d.day
        ORDER BY d.day
        """,
        chart_id,
    )
    return [int(record["total"]) for record in records]


async def comment_trend(connection: Connection, chart_id: str) -> list[int]:
    """Total comments at the end of each of the last 7 days, oldest first.

    Args:
        connection: Database connection.
        chart_id: Chart id.

    Returns:
        list[int]: Seven running totals.
    """
    records = await connection.fetch(
        """
        WITH days AS (
            SELECT generate_series(CURRENT_DATE - INTERVAL '6 days', CURRENT_DATE, INTERVAL '1 day')::date AS day
        )
        SELECT d.day, COUNT(cm.id) AS total
        FROM days d
        LEFT JOIN charts ch ON ch.id = $1 AND ch.status <> 'PRIVATE'
        LEFT JOIN comments cm ON cm.chart_id = ch.id AND cm.created_at::date <= d.day
        GROUP BY d.day
        ORDER BY d.day
        """,
        chart_id,
    )
    return [int(record["total"]) for record in records]
