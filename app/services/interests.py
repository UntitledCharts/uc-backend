import math
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Protocol

from app.auth.principal import Principal
from app.database import charts as charts_db
from app.database import interests as interests_db
from app.database.charts import ChartRow
from app.database.core import Connection
from app.database.interests import InterestKind, InterestRow, InterestStateRow
from app.settings import InterestConstants, RatingLimits
from app.models.schemas import History
from app.tag_query import AllOf, AnyOf, HasTag, NoneOf, TagExpression, tags_in
from app.tag_query import parse as parse_tag_query
from app.tags import AUTOMATIC_TAGS, official_tag_names

ChartAction = Literal[
    "open", "like", "replay", "comment", "preview", "dwell", "open_in_sonolus", "download"
]
Signals = dict[tuple[InterestKind, str], float]

SEARCH_MEMORY_SIZE = 10000
TAG_PRIOR = 5.0
MAX_LOG_LIFT = 2.0
LEVEL_SPREAD = 1.0

_recent_searches: OrderedDict[tuple[str, tuple[object, ...]], float] = OrderedDict()


class ChartTraits(Protocol):
    """What interest recording reads from a chart."""

    @property
    def rating(self) -> Decimal:
        """Chart rating."""
        ...

    @property
    def difficulty(self) -> str | None:
        """Difficulty name."""
        ...

    @property
    def tags(self) -> list[str]:
        """Official tags."""
        ...

    @property
    def author(self) -> str:
        """Owner account id."""
        ...

    @property
    def chart_tier(self) -> int:
        """Staff tier."""
        ...


@dataclass
class Activity:
    """What one action adds to an account's interests.

    Attributes:
        signals: Weight added per interest.
        clock: How far the account's clock moves.
        seen: Weight added to the engaged charts count.
        reviewed_seen: Weight added to the engaged reviewed charts count.
    """

    signals: Signals = field(default_factory=dict)
    clock: float = 0.0
    seen: float = 0.0
    reviewed_seen: float = 0.0

    def add(self, kind: InterestKind, key: str, weight: float) -> None:
        """Add weight to one interest.

        Args:
            kind: Interest kind.
            key: Interest key.
            weight: Weight, negative for something avoided.
        """
        self.signals[(kind, key)] = self.signals.get((kind, key), 0.0) + weight


@dataclass
class Profile:
    """An account's interests, decayed to its current clock.

    Attributes:
        clock: Total action weight so far.
        seen: Decayed weight of charts engaged with.
        reviewed_seen: Decayed weight of reviewed charts engaged with.
        scores: Effective weight per interest.
    """

    clock: float = 0.0
    seen: float = 0.0
    reviewed_seen: float = 0.0
    scores: dict[tuple[InterestKind, str], float] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        """Whether nothing was recorded.

        Returns:
            bool: True without any interest.
        """
        return not self.scores


@dataclass
class Preferences:
    """What a profile says about which charts an account likes.

    Attributes:
        levels: Share of level weight per level.
        difficulties: Share of difficulty weight per difficulty.
        tags: Log of how much more often than the site average the account seeks out each tag.
        tiers: Log of how much more often than the site average the account engages with each
            staff tier.
        charters: Share of charter weight per owner account.
        strength: How much activity the preferences rest on.
    """

    levels: dict[int, float] = field(default_factory=dict)
    difficulties: dict[str, float] = field(default_factory=dict)
    tags: dict[str, float] = field(default_factory=dict)
    tiers: dict[int, float] = field(default_factory=dict)
    charters: dict[str, float] = field(default_factory=dict)
    strength: float = 0.0

    def level_match(self, rating: Decimal | float) -> float:
        """How well a rating fits the account's levels.

        Args:
            rating: Chart rating.

        Returns:
            float: From 0 for levels never engaged with to about 1 at the favourite level.
        """
        if not self.levels:
            return 0.0
        top = max(self.levels.values())
        value = float(rating)
        density = sum(
            share * math.exp(-((value - level) ** 2) / (2 * LEVEL_SPREAD**2))
            for level, share in self.levels.items()
        )
        return min(1.0, density / top) if top > 0 else 0.0

    def tag_match(self, tags: list[str]) -> float:
        """Average log lift of a chart's tags.

        Args:
            tags: Official tags.

        Returns:
            float: Positive for sought-out tags, negative for avoided ones, 0 without opinion.
        """
        known = [self.tags[tag] for tag in tags if tag in self.tags]
        return sum(known) / len(known) if known else 0.0

    def match(self, chart: ChartRow) -> float:
        """Score how well a chart fits the preferences.

        Args:
            chart: The chart.

        Returns:
            float: Roughly 0 to 4, higher for a better fit.
        """
        score = self.level_match(chart.rating)
        if chart.difficulty is not None and self.difficulties:
            top = max(self.difficulties.values())
            score += self.difficulties.get(chart.difficulty, 0.0) / top if top > 0 else 0.0
        score += 0.5 * self.tag_match(chart.tags)
        score += 0.1 * self.tiers.get(chart.chart_tier, 0.0)
        if self.charters:
            top = max(self.charters.values())
            score += 1.5 * self.charters.get(chart.author, 0.0) / top if top > 0 else 0.0
        return score


def tracked_account(principal: Principal) -> str | None:
    """Find the account a request's activity is recorded for.

    Args:
        principal: The caller.

    Returns:
        str | None: The account id, None for anonymous callers and OAuth apps.
    """
    if principal.account is None or principal.is_oauth:
        return None
    return principal.account.sonolus_id


def level_key(rating: Decimal | float) -> str:
    """Interest key of a chart rating.

    Args:
        rating: Chart rating.

    Returns:
        str: The whole level.
    """
    return str(math.floor(rating))


def chart_activity(
    chart: ChartTraits, action: ChartAction, weight: float, reviewed: bool
) -> Activity:
    """Work out what an action on a chart adds.

    Opening only counts for the level and difficulty. Other actions also count its tags (manual
    ones only once a reviewer reviewed the current revision), owner and, when reviewed, staff tier.

    Args:
        chart: The chart.
        action: What the account did.
        weight: Weight of the action.
        reviewed: Whether a reviewer reviewed the chart's current revision.

    Returns:
        Activity: The additions.
    """
    activity = Activity(clock=weight)
    activity.add("level", level_key(chart.rating), weight)
    if chart.difficulty is not None:
        activity.add("difficulty", chart.difficulty, weight)
    if action == "open":
        return activity
    for tag in chart.tags:
        if reviewed or tag in AUTOMATIC_TAGS:
            activity.add("tag", tag, weight)
    activity.add("charter", chart.author, weight)
    activity.seen = weight
    if reviewed:
        activity.add("tier", str(chart.chart_tier), weight)
        activity.reviewed_seen = weight
    return activity


def split_tags(expression: TagExpression, negated: bool = False) -> tuple[set[str], set[str]]:
    """Split a tag query into the tags asked for and the tags excluded.

    Args:
        expression: Tag query.
        negated: Whether the expression sits under an odd number of NOTs.

    Returns:
        tuple[set[str], set[str]]: Wanted tags and excluded tags.
    """
    if isinstance(expression, HasTag):
        return (set(), {expression.tag}) if negated else ({expression.tag}, set())
    if isinstance(expression, NoneOf):
        return split_tags(expression.part, not negated)
    wanted: set[str] = set()
    excluded: set[str] = set()
    parts: list[TagExpression] = (
        list(expression.parts) if isinstance(expression, (AllOf, AnyOf)) else []
    )
    for part in parts:
        more, less = split_tags(part, negated)
        wanted |= more
        excluded |= less
    return wanted, excluded


def search_activity(
    constants: InterestConstants,
    rating: RatingLimits,
    tag_query: TagExpression | None,
    min_rating: int | None,
    max_rating: int | None,
    difficulty: str | None,
    chart_tiers: frozenset[int] | None,
) -> Activity | None:
    """Work out what a structured search adds.

    Asked-for tags gain weight and excluded ones lose it; a level range, cut to the levels charts
    can have, spreads its weight over its width unless it is wider than the limit or open-ended.

    Args:
        constants: Interest constants.
        rating: Chart rating limits.
        tag_query: Tag filter.
        min_rating: Lowest level searched.
        max_rating: Highest level searched.
        difficulty: Difficulty searched.
        chart_tiers: Staff tiers searched.

    Returns:
        Activity | None: The additions, None when the search filtered on nothing counted.
    """
    weight = constants.weights.search
    activity = Activity(clock=weight)
    if tag_query is not None:
        wanted, excluded = split_tags(tag_query)
        for tag in wanted - excluded:
            activity.add("tag", tag, weight)
        for tag in excluded - wanted:
            activity.add("tag", tag, -weight)
    if min_rating is not None and max_rating is not None:
        low, high = max(min_rating, rating.min), min(max_rating, rating.max)
        width = high - low + 1
        if 0 < width <= constants.max_level_span:
            for level in range(low, high + 1):
                activity.add("level", str(level), weight / width)
    if difficulty is not None:
        activity.add("difficulty", difficulty, weight)
    if chart_tiers and chart_tiers != frozenset({0, 1, 2}):
        for tier in chart_tiers:
            activity.add("tier", str(tier), weight / len(chart_tiers))
    return activity if activity.signals else None


def own_chart_activity(
    weight: float,
    tags: list[str],
    rating: Decimal | None,
    difficulty: str | None,
) -> Activity | None:
    """Work out what the tags, level and difficulty an account gives its own chart add.

    Args:
        weight: Own chart weight.
        tags: Official tags newly given.
        rating: New rating, None when unchanged.
        difficulty: New difficulty, None when unchanged or cleared.

    Returns:
        Activity | None: The additions, None when nothing counts.
    """
    activity = Activity(clock=weight)
    for tag in tags:
        activity.add("tag", tag, weight)
    if rating is not None:
        activity.add("level", level_key(rating), weight)
    if difficulty is not None:
        activity.add("difficulty", difficulty, weight)
    return activity if activity.signals else None


def apply(profile: Profile, activity: Activity, half_life: float) -> None:
    """Add an activity to an in-memory profile, decaying it like the database does.

    Args:
        profile: The profile.
        activity: What to add.
        half_life: Clock distance over which a weight halves.
    """
    decay = 0.5 ** (activity.clock / half_life)
    profile.clock += activity.clock
    profile.seen = profile.seen * decay + activity.seen
    profile.reviewed_seen = profile.reviewed_seen * decay + activity.reviewed_seen
    for key in profile.scores:
        profile.scores[key] *= decay
    for key, weight in activity.signals.items():
        profile.scores[key] = profile.scores.get(key, 0.0) + weight


def profile_from_rows(
    state: InterestStateRow | None, rows: list[InterestRow], half_life: float
) -> Profile:
    """Build a profile from stored interests, decaying each to the current clock.

    Args:
        state: The account's clocks.
        rows: Stored interests.
        half_life: Clock distance over which a weight halves.

    Returns:
        Profile: The profile.
    """
    if state is None:
        return Profile()
    return Profile(
        clock=state.clock,
        seen=state.seen,
        reviewed_seen=state.reviewed_seen,
        scores={
            (row.kind, row.key): row.score * 0.5 ** ((state.clock - row.clock) / half_life)
            for row in rows
        },
    )


def level_weights(profile: Profile | None) -> dict[int, float]:
    """Read the level interests of a profile.

    Args:
        profile: The profile, None when tracking is off.

    Returns:
        dict[int, float]: Weight per level.
    """
    if profile is None:
        return {}
    weights: dict[int, float] = {}
    for (kind, key), score in profile.scores.items():
        if kind == "level" and key.lstrip("-").isdigit():
            weights[int(key)] = score
    return weights


def preferences(profile: Profile, site_shares: dict[tuple[str, str], float]) -> Preferences:
    """Turn a profile into preferences.

    Tag and tier weights are compared with how common they are on the site, so a tag on most
    charts doesn't look like everyone's favourite.

    Args:
        profile: The profile.
        site_shares: Site-wide share per tag and tier.

    Returns:
        Preferences: The preferences.
    """
    grouped: dict[InterestKind, dict[str, float]] = defaultdict(dict)
    for (kind, key), score in profile.scores.items():
        grouped[kind][key] = score
    result = Preferences(strength=profile.clock)

    def shares(values: dict[str, float]) -> dict[str, float]:
        positive = {key: value for key, value in values.items() if value > 0}
        total = sum(positive.values())
        return {key: value / total for key, value in positive.items()} if total > 0 else {}

    for key, share in shares(grouped["level"]).items():
        if key.lstrip("-").isdigit():
            result.levels[int(key)] = share
    result.difficulties = shares(grouped["difficulty"])
    result.charters = shares(grouped["charter"])

    def lift(score: float, exposure: float, site: float) -> float:
        site = max(site, 0.01)
        rate = (score + TAG_PRIOR * site) / (exposure + TAG_PRIOR)
        return max(-MAX_LOG_LIFT, min(MAX_LOG_LIFT, math.log(max(rate, 1e-6) / site)))

    for tag, score in grouped["tag"].items():
        exposure = profile.seen if tag in AUTOMATIC_TAGS else profile.reviewed_seen
        result.tags[tag] = lift(score, exposure, site_shares.get(("tag", tag), 0.05))
    for tier, score in grouped["tier"].items():
        if tier.isdigit():
            result.tiers[int(tier)] = lift(
                score, profile.reviewed_seen, site_shares.get(("tier", tier), 0.05)
            )
    return result


async def load_profile(
    connection: Connection, sonolus_id: str, constants: InterestConstants
) -> Profile | None:
    """Load an account's profile, unless it turned tracking off.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        constants: Interest constants.

    Returns:
        Profile | None: The profile, None when tracking is off.
    """
    if not await interests_db.tracking_allowed(connection, sonolus_id, False):
        return None
    state, rows = await interests_db.get_profile(connection, sonolus_id)
    return profile_from_rows(state, rows, constants.half_life_actions)


def history_searches(
    constants: InterestConstants, rating: RatingLimits, history: History
) -> list[Activity]:
    """Turn a logged-out browser's latest searches into activities, skipping invalid ones.

    Args:
        constants: Interest constants.
        rating: Chart rating limits.
        history: The history.

    Returns:
        list[Activity]: The activities, oldest first.
    """
    limit = constants.max_history_searches
    activities: list[Activity] = []
    for search in history.searches[-limit:] if limit else []:
        expression: TagExpression | None = None
        if search.tag_query and search.tag_query.strip():
            try:
                expression = parse_tag_query(search.tag_query)
            except ValueError:
                continue
            if tags_in(expression) - official_tag_names():
                continue
        tiers: frozenset[int] | None = None
        if search.chart_tiers is not None:
            parts = [part.strip() for part in search.chart_tiers.split(",") if part.strip()]
            if not all(part in ("0", "1", "2") for part in parts):
                continue
            tiers = frozenset(int(part) for part in parts)
        activity = search_activity(
            constants,
            rating,
            expression,
            search.min_rating,
            search.max_rating,
            search.difficulty,
            tiers,
        )
        if activity is not None:
            activities.append(activity)
    return activities


async def history_activities(
    connection: Connection, constants: InterestConstants, rating: RatingLimits, history: History
) -> list[Activity]:
    """Turn a logged-out browser's history into activities, charts counting as looked at.

    Args:
        connection: Database connection.
        constants: Interest constants.
        rating: Chart rating limits.
        history: The history; only the latest entries count.

    Returns:
        list[Activity]: Searches first, then the charts in order.
    """
    chart_ids = list(dict.fromkeys(history.chart_ids[-constants.max_history_charts :]))
    charts = await charts_db.get_charts(connection, chart_ids)
    reviewed = await interests_db.reviewed_charts(connection, list(charts))
    activities = history_searches(constants, rating, history)
    for chart_id in chart_ids:
        chart = charts.get(chart_id)
        if chart is None or chart.status != "PUBLIC" or chart.hidden:
            continue
        activities.append(
            chart_activity(chart, "dwell", constants.weights.dwell, chart.id in reviewed)
        )
    return activities


async def history_profile(
    connection: Connection, constants: InterestConstants, rating: RatingLimits, history: History
) -> Profile:
    """Build a throwaway profile from a logged-out browser's history.

    Args:
        connection: Database connection.
        constants: Interest constants.
        rating: Chart rating limits.
        history: The history.

    Returns:
        Profile: The profile.
    """
    profile = Profile()
    for activity in await history_activities(connection, constants, rating, history):
        apply(profile, activity, constants.half_life_actions)
    return profile


async def record(
    connection: Connection, sonolus_id: str, activity: Activity, constants: InterestConstants
) -> None:
    """Store an activity in an account's interests.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        activity: What to add.
        constants: Interest constants.
    """
    if not activity.signals and not activity.clock:
        return
    await interests_db.add_interests(
        connection,
        sonolus_id,
        activity.signals,
        activity.clock,
        activity.seen,
        activity.reviewed_seen,
        constants.half_life_actions,
    )


async def record_chart(
    connection: Connection,
    sonolus_id: str,
    chart: ChartRow,
    action: ChartAction,
    constants: InterestConstants,
) -> None:
    """Record an action on someone else's chart, when the account allows tracking.

    Actions on the account's own charts and charts it collaborates on are left out, as is every
    action while it holds a staff permission.

    Args:
        connection: Database connection.
        sonolus_id: Acting account id.
        chart: The chart.
        action: What the account did.
        constants: Interest constants.
    """
    weight = getattr(constants.weights, action)
    if weight <= 0:
        return
    context = await interests_db.chart_context(connection, sonolus_id, chart.id)
    if context is None:
        return
    allowed, reviewed, member = context
    if not allowed or member:
        return
    await record(connection, sonolus_id, chart_activity(chart, action, weight, reviewed), constants)


async def record_search(
    connection: Connection,
    sonolus_id: str,
    constants: InterestConstants,
    rating: RatingLimits,
    tag_query: TagExpression | None,
    min_rating: int | None,
    max_rating: int | None,
    difficulty: str | None,
    chart_tiers: frozenset[int] | None,
) -> None:
    """Record a structured search, counting a repeat within the window once.

    Args:
        connection: Database connection.
        sonolus_id: Searching account id.
        constants: Interest constants.
        rating: Chart rating limits.
        tag_query: Tag filter.
        min_rating: Lowest level searched.
        max_rating: Highest level searched.
        difficulty: Difficulty searched.
        chart_tiers: Staff tiers searched.
    """
    activity = search_activity(
        constants, rating, tag_query, min_rating, max_rating, difficulty, chart_tiers
    )
    if activity is None:
        return
    now = time.monotonic()
    key = (
        sonolus_id,
        tuple(
            sorted(
                (kind, item, round(weight, 6)) for (kind, item), weight in activity.signals.items()
            )
        ),
    )
    seen_at = _recent_searches.get(key)
    if seen_at is not None and now - seen_at < constants.search_repeat_seconds:
        return
    _recent_searches[key] = now
    _recent_searches.move_to_end(key)
    while len(_recent_searches) > SEARCH_MEMORY_SIZE:
        _recent_searches.popitem(last=False)
    if not await interests_db.tracking_allowed(connection, sonolus_id, True):
        return
    await record(connection, sonolus_id, activity, constants)


async def record_activity(
    connection: Connection, sonolus_id: str, activity: Activity, constants: InterestConstants
) -> None:
    """Record a deliberate activity, like a tag click or an own chart's tags, when allowed.

    Args:
        connection: Database connection.
        sonolus_id: Account id.
        activity: What to add.
        constants: Interest constants.
    """
    if await interests_db.tracking_allowed(connection, sonolus_id, True):
        await record(connection, sonolus_id, activity, constants)
