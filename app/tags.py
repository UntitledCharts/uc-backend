import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

FILE = Path(__file__).resolve().parent.parent / "tags.json"
REQUIRED_KEYS = frozenset({"tag", "name_key", "description_key"})
OPTIONAL_KEYS = frozenset({"manual", "warning", "exclusive_with", "sonolus_server_translation"})

LONG_TAG = "long"
SHORT_TAG = "short"
DYNAMIC_STAGES_TAG = "dynamic_stages"
AUTOMATIC_TAGS = (LONG_TAG, SHORT_TAG, DYNAMIC_STAGES_TAG)


@dataclass(frozen=True)
class OfficialTag:
    """A tag charts can be given from the official list.

    Attributes:
        tag: The tag as stored on charts.
        name_key: Localization key of the tag's display name; clients translate it.
        description_key: Localization key of the tag's description; clients translate it.
        manual: Whether owners and staff choose it; otherwise only the server sets it.
        warning: Whether clients show it as a warning, ahead of the other tags.
        exclusive_with: Tags a chart can't have together with this one.
        sonolus_server_translation: Sonolus's own text for the name, such as ``#GIMMICK``, which the
            Sonolus server shows instead of its translation of name_key; None without one.
    """

    tag: str
    name_key: str
    description_key: str
    manual: bool
    warning: bool
    exclusive_with: tuple[str, ...]
    sonolus_server_translation: str | None


def _text(entry: dict[str, Any], key: str) -> str:
    """Read a required non-empty text value of a tags.json entry.

    Args:
        entry: The entry.
        key: The key.

    Returns:
        str: The value.
    """
    value = entry[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{FILE.name}: {key} must be non-empty text")
    return value


def _flag(entry: dict[str, Any], key: str, default: bool) -> bool:
    """Read an optional true/false value of a tags.json entry.

    Args:
        entry: The entry.
        key: The key.
        default: Value when the key is left out.

    Returns:
        bool: The value.
    """
    value = entry.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{FILE.name}: {key} must be true or false")
    return value


@lru_cache(maxsize=1)
def official_tags() -> tuple[OfficialTag, ...]:
    """Read the official tags from tags.json, warning tags first and otherwise in file order.

    Returns:
        tuple[OfficialTag, ...]: The tags in display order.
    """
    data = json.loads(FILE.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{FILE.name} must hold a list of tags")
    tags: list[OfficialTag] = []
    for entry in data:
        if not isinstance(entry, dict) or not REQUIRED_KEYS <= set(entry):
            raise ValueError(f"{FILE.name}: every tag needs tag, name_key and description_key")
        unknown = set(entry) - REQUIRED_KEYS - OPTIONAL_KEYS
        if unknown:
            raise ValueError(f"{FILE.name}: unknown keys {sorted(unknown)}")
        exclusive = entry.get("exclusive_with", [])
        if not isinstance(exclusive, list) or not all(isinstance(t, str) for t in exclusive):
            raise ValueError(f"{FILE.name}: exclusive_with must be a list of tags")
        tags.append(
            OfficialTag(
                tag=_text(entry, "tag"),
                name_key=_text(entry, "name_key"),
                description_key=_text(entry, "description_key"),
                manual=_flag(entry, "manual", True),
                warning=_flag(entry, "warning", False),
                exclusive_with=tuple(exclusive),
                sonolus_server_translation=(
                    _text(entry, "sonolus_server_translation")
                    if "sonolus_server_translation" in entry
                    else None
                ),
            )
        )
    by_name = {tag.tag: tag for tag in tags}
    if len(by_name) != len(tags):
        raise ValueError(f"{FILE.name} lists a tag twice")
    for tag in tags:
        for other in tag.exclusive_with:
            if other not in by_name or other == tag.tag:
                raise ValueError(f"{FILE.name}: {tag.tag} is exclusive with unknown tag {other}")
            if tag.tag not in by_name[other].exclusive_with:
                raise ValueError(f"{FILE.name}: {other} must also be exclusive with {tag.tag}")
    for name in AUTOMATIC_TAGS:
        if name not in by_name or by_name[name].manual:
            raise ValueError(f"{FILE.name}: {name} must be listed with manual false")
    return tuple(sorted(tags, key=lambda tag: not tag.warning))


def official_tag_names() -> frozenset[str]:
    """List every official tag.

    Returns:
        frozenset[str]: The official tags.
    """
    return frozenset(tag.tag for tag in official_tags())


def manual_tag_names() -> frozenset[str]:
    """List the official tags owners and staff choose.

    Returns:
        frozenset[str]: The manual tags.
    """
    return frozenset(tag.tag for tag in official_tags() if tag.manual)


def exclusive_tags(tag: str) -> tuple[str, ...]:
    """List the tags a chart can't have together with a tag.

    Args:
        tag: An official tag.

    Returns:
        tuple[str, ...]: The exclusive tags.
    """
    return next((entry.exclusive_with for entry in official_tags() if entry.tag == tag), ())


def automatic_tags(
    chart_seconds: float, dynamic_stages: bool, long_seconds: float, short_seconds: float
) -> list[str]:
    """Work out the tags the server sets on a chart.

    Args:
        chart_seconds: Time of the chart's last note.
        dynamic_stages: Whether the chart uses dynamic stage features.
        long_seconds: Charts longer than this are long.
        short_seconds: Charts shorter than this are short.

    Returns:
        list[str]: The automatic tags.
    """
    tags: list[str] = []
    if chart_seconds > long_seconds:
        tags.append(LONG_TAG)
    if chart_seconds < short_seconds:
        tags.append(SHORT_TAG)
    if dynamic_stages:
        tags.append(DYNAMIC_STAGES_TAG)
    return tags


def manual_part(tags: list[str]) -> list[str]:
    """Keep the chosen tags of a chart's tags, dropping the automatic ones.

    Args:
        tags: A chart's official tags.

    Returns:
        list[str]: The manual tags.
    """
    manual = manual_tag_names()
    return [tag for tag in tags if tag in manual]


def automatic_part(tags: list[str]) -> list[str]:
    """Keep the automatic tags of a chart's tags.

    Args:
        tags: A chart's official tags.

    Returns:
        list[str]: The automatic tags.
    """
    return [tag for tag in tags if tag in AUTOMATIC_TAGS]


def combine(manual: list[str], automatic: list[str]) -> list[str]:
    """Combine chosen and automatic tags in display order.

    Args:
        manual: Tags the owner or staff chose.
        automatic: Tags the server set.

    Returns:
        list[str]: Every tag once, warning tags first, otherwise in tags.json order.
    """
    chosen = set(manual) | set(automatic)
    return [tag.tag for tag in official_tags() if tag.tag in chosen]
