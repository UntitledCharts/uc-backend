from dataclasses import dataclass
from typing import Literal

from app.auth.catalog import ADMIN_BADGE_PERMISSIONS

BadgeKind = Literal["automatic", "script", "grantable"]


@dataclass(frozen=True)
class BadgeDefinition:
    """A badge accounts can hold.

    Attributes:
        max_level: Highest level the badge can be granted at.
        name_key: Localization key of the badge name; clients translate it.
        description_key: Localization key of the badge description; clients translate it.
        images: Image file name per level, inside the public assets' badges folder.
        kind: ``automatic`` when staff permissions give it, ``script`` when only the
            account_badge script grants it, ``grantable`` when badge.manage holders can grant it
            through the API too.
    """

    max_level: int
    name_key: str
    description_key: str
    images: dict[int, str]
    kind: BadgeKind


def _badge(name: str, kind: BadgeKind) -> BadgeDefinition:
    """Define a single-level badge with the usual keys and image name.

    Args:
        name: Badge name.
        kind: How accounts get it.

    Returns:
        BadgeDefinition: The badge.
    """
    return BadgeDefinition(
        max_level=1,
        name_key=f"badges.{name}.name",
        description_key=f"badges.{name}.description",
        images={1: f"{name}-1.png"},
        kind=kind,
    )


BADGES: dict[str, BadgeDefinition] = {
    "owner": _badge("owner", "script"),
    "admin": _badge("admin", "automatic"),
    "mod": _badge("mod", "automatic"),
    "developer": _badge("developer", "script"),
    "translator": _badge("translator", "grantable"),
}


def automatic_badges(permissions: frozenset[str]) -> list[str]:
    """Work out the staff badge an account's permissions give it.

    Args:
        permissions: The account's staff permissions, roles expanded.

    Returns:
        list[str]: ``admin`` with any admin permission, ``mod`` with any other staff
            permission, otherwise nothing.
    """
    if permissions & ADMIN_BADGE_PERMISSIONS:
        return ["admin"]
    return ["mod"] if permissions else []


def badges_of_kind(*kinds: BadgeKind) -> list[str]:
    """List the badges of some kinds, in catalog order.

    Args:
        *kinds: Badge kinds.

    Returns:
        list[str]: The badge names.
    """
    return [name for name, badge in BADGES.items() if badge.kind in kinds]


def display_order(badge: str) -> int:
    """Rank a badge for display, following the catalog order.

    Args:
        badge: Badge name.

    Returns:
        int: Position in the catalog; unknown badges go last.
    """
    names = list(BADGES)
    return names.index(badge) if badge in names else len(names)


def image_asset(badge: str, level: int) -> str | None:
    """Find the public asset path of a badge level's image.

    Args:
        badge: Badge name.
        level: Badge level.

    Returns:
        str | None: Path inside the assets folder, or None for an unknown badge or level.
    """
    definition = BADGES.get(badge)
    if definition is None or level not in definition.images:
        return None
    return f"badges/{definition.images[level]}"
