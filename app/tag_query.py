import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MAX_DEPTH = 8
MAX_TAGS = 32


@dataclass(frozen=True)
class HasTag:
    """Matches charts that have one official tag.

    Attributes:
        tag: The tag.
    """

    tag: str


@dataclass(frozen=True)
class AllOf:
    """Matches charts every part matches.

    Attributes:
        parts: The parts.
    """

    parts: tuple["TagExpression", ...]


@dataclass(frozen=True)
class AnyOf:
    """Matches charts at least one part matches.

    Attributes:
        parts: The parts.
    """

    parts: tuple["TagExpression", ...]


@dataclass(frozen=True)
class NoneOf:
    """Matches charts the inner expression doesn't match.

    Attributes:
        part: The inner expression.
    """

    part: "TagExpression"


TagExpression = HasTag | AllOf | AnyOf | NoneOf


def parse(text: str) -> TagExpression:
    """Parse a JSON tag expression such as ``{"and": [{"tag": "a"}, {"not": {"tag": "b"}}]}``.

    Args:
        text: The JSON text.

    Returns:
        TagExpression: The expression.
    """
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("not valid JSON") from None
    count = [0]
    return _node(data, 1, count)


def _node(data: Any, depth: int, count: list[int]) -> TagExpression:
    """Turn one JSON node into an expression.

    Args:
        data: The decoded JSON node.
        depth: Nesting depth of this node, from 1.
        count: Tags seen so far, shared across the whole expression.

    Returns:
        TagExpression: The expression.
    """
    if depth > MAX_DEPTH:
        raise ValueError(f"nested deeper than {MAX_DEPTH}")
    if not isinstance(data, dict) or len(data) != 1:
        raise ValueError(
            'every node must be an object with exactly one of "tag", "and", "or", "not"'
        )
    ((key, value),) = data.items()
    if key == "tag":
        if not isinstance(value, str) or not value:
            raise ValueError('"tag" must be non-empty text')
        count[0] += 1
        if count[0] > MAX_TAGS:
            raise ValueError(f"more than {MAX_TAGS} tags")
        return HasTag(value)
    if key in ("and", "or"):
        if not isinstance(value, list) or not value:
            raise ValueError(f'"{key}" must be a non-empty list')
        parts = tuple(_node(part, depth + 1, count) for part in value)
        return AllOf(parts) if key == "and" else AnyOf(parts)
    if key == "not":
        return NoneOf(_node(value, depth + 1, count))
    raise ValueError(f'unknown node "{key}"')


def tags_in(expression: TagExpression) -> set[str]:
    """List every tag an expression mentions.

    Args:
        expression: The expression.

    Returns:
        set[str]: The tags.
    """
    if isinstance(expression, HasTag):
        return {expression.tag}
    if isinstance(expression, NoneOf):
        return tags_in(expression.part)
    return set().union(*(tags_in(part) for part in expression.parts))


def to_sql(expression: TagExpression, param: Callable[[Any], str], column: str = "c.tags") -> str:
    """Build the SQL condition of an expression.

    Args:
        expression: The expression.
        param: Adds a query parameter and returns its placeholder.
        column: The tags column.

    Returns:
        str: The condition.
    """
    if isinstance(expression, HasTag):
        return f"{column} @> ARRAY[{param(expression.tag)}]::text[]"
    if isinstance(expression, NoneOf):
        return f"NOT {to_sql(expression.part, param, column)}"
    joiner = " AND " if isinstance(expression, AllOf) else " OR "
    return "(" + joiner.join(to_sql(part, param, column) for part in expression.parts) + ")"
