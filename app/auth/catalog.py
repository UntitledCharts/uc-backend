from collections.abc import Iterable
from typing import Literal

StaffPermission = Literal[
    "chart.visibility",
    "chart.delete",
    "chart.restore",
    "chart.hard_delete",
    "chart.view_hidden",
    "chart.tier",
    "chart.force_spotlight",
    "chart.review",
    "chart.metadata",
    "comment.delete",
    "leaderboard.delete",
    "notification.send",
    "report.manage",
    "staff.log",
    "account.ban",
    "account.delete",
    "staff.manage",
    "badge.manage",
    "account.hard_delete",
    "resources.moderate",
    "resources.official",
    "role.mod",
    "role.admin",
    "role.superadmin",
]

MOD_PERMISSIONS: frozenset[str] = frozenset(
    {
        "chart.visibility",
        "chart.delete",
        "chart.restore",
        "chart.view_hidden",
        "chart.tier",
        "chart.review",
        "chart.metadata",
        "comment.delete",
        "leaderboard.delete",
        "notification.send",
        "report.manage",
        "staff.log",
        "resources.moderate",
    }
)

ADMIN_PERMISSIONS: frozenset[str] = MOD_PERMISSIONS | frozenset(
    {"chart.force_spotlight", "account.ban", "account.delete", "staff.manage", "badge.manage"}
)

SUPERADMIN_PERMISSIONS: frozenset[str] = frozenset(
    {"chart.hard_delete", "account.hard_delete", "resources.official"}
)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "role.superadmin": ADMIN_PERMISSIONS | SUPERADMIN_PERMISSIONS | frozenset({"role.admin"}),
    "role.admin": ADMIN_PERMISSIONS | frozenset({"role.mod"}),
    "role.mod": MOD_PERMISSIONS,
}

# not a role, handling a report needs the tools to act on it
REPORT_PERMISSIONS: frozenset[str] = frozenset(
    {
        "chart.visibility",
        "chart.metadata",
        "chart.delete",
        "chart.view_hidden",
        "chart.restore",
        "leaderboard.delete",
        "comment.delete",
        "resources.moderate",
    }
)

PERMISSION_INCLUDES: dict[str, frozenset[str]] = {
    **ROLE_PERMISSIONS,
    "report.manage": REPORT_PERMISSIONS,
}

ALL_STAFF_PERMISSIONS: frozenset[str] = (
    ADMIN_PERMISSIONS | SUPERADMIN_PERMISSIONS | frozenset(ROLE_PERMISSIONS)
)

ADMIN_BADGE_PERMISSIONS: frozenset[str] = (
    (ADMIN_PERMISSIONS - MOD_PERMISSIONS)
    | SUPERADMIN_PERMISSIONS
    | frozenset({"role.admin", "role.superadmin"})
)


def effective_permissions(permissions: Iterable[str]) -> frozenset[str]:
    """Expand roles, and permissions that include others, into everything they include.

    Args:
        permissions: Permissions granted to an account.

    Returns:
        frozenset[str]: The granted permissions plus everything they include.
    """
    held = set(permissions)
    pending = [permission for permission in held if permission in PERMISSION_INCLUDES]
    while pending:
        for included in PERMISSION_INCLUDES[pending.pop()]:
            if included not in held:
                held.add(included)
                if included in PERMISSION_INCLUDES:
                    pending.append(included)
    return frozenset(held)


def included_by(permission: str, granted: Iterable[str]) -> str | None:
    """Find the granted role or permission that includes a permission.

    Args:
        permission: The permission.
        granted: Permissions granted to an account.

    Returns:
        str | None: The outermost granted one including it, roles first, None when none does.
    """
    for including in PERMISSION_INCLUDES:
        if (
            including in granted
            and including != permission
            and permission in effective_permissions([including])
        ):
            return including
    return None


def permission_description_key(permission: str) -> str:
    """Name the localization key of a permission's description.

    Args:
        permission: Permission name.

    Returns:
        str: The key; clients translate it.
    """
    return f"permissions.{permission.replace('.', '_')}"


ChartPermission = Literal["read", "edit.files", "edit.metadata", "visibility", "credit", "manage"]

ALL_CHART_PERMISSIONS: frozenset[str] = frozenset(
    {"read", "edit.files", "edit.metadata", "visibility", "credit", "manage"}
)


def with_read(permissions: Iterable[str]) -> list[str]:
    """Add the read permission that every other chart permission includes.

    Args:
        permissions: Chart permissions.

    Returns:
        list[str]: The permissions, sorted, with read added when any other one is present.
    """
    granted = set(permissions)
    if granted - {"read"}:
        granted.add("read")
    return sorted(granted)


OAuthScope = Literal[
    "chart:read",
    "chart:upload",
    "chart:edit",
    "chart:metadata",
    "chart:visibility",
    "chart:delete",
    "chart:like",
    "comment:write",
    "leaderboard:delete",
    "notifications:read",
    "notifications:mark",
    "notifications:delete",
    "notifications:chart",
    "user:read",
    "user:description",
    "user:avatar",
    "user:banner",
]

SCOPE_DESCRIPTIONS: dict[str, str] = {
    "chart:read": "List and open all of your charts, including the unlisted and private ones.",
    "chart:upload": "Upload new charts as you.",
    "chart:edit": "Replace the files (chart, audio, jacket, background, preview) of your charts.",
    "chart:metadata": "Edit the metadata (title, artists, tags, rating, description) of your charts.",
    "chart:visibility": "Publish, unlist, or hide your charts, and schedule them to publish.",
    "chart:delete": "Delete your charts.",
    "chart:like": "Like and unlike charts as you.",
    "comment:write": "Post and delete your comments.",
    "leaderboard:delete": "Delete your leaderboard records.",
    "notifications:read": "Read your notifications, collaboration invites and ownership offers.",
    "notifications:mark": "Mark your notifications read or unread.",
    "notifications:delete": "Delete your notifications.",
    "notifications:chart": "Mute or unmute notifications about a chart.",
    "user:read": "Read your account information.",
    "user:description": "Change your profile description.",
    "user:avatar": "Change or remove your profile picture.",
    "user:banner": "Change or remove your profile background.",
}

SCOPE_PARENTS: dict[str, str] = {
    "chart:upload": "chart:read",
    "chart:edit": "chart:read",
    "chart:metadata": "chart:read",
    "chart:visibility": "chart:read",
    "chart:delete": "chart:read",
    "notifications:mark": "notifications:read",
    "notifications:delete": "notifications:read",
    "notifications:chart": "notifications:read",
    "user:description": "user:read",
    "user:avatar": "user:read",
    "user:banner": "user:read",
}

ALL_SCOPES: tuple[str, ...] = tuple(SCOPE_DESCRIPTIONS)


def with_parents(scopes: Iterable[str]) -> list[str]:
    """Add every known scope's parents, since a scope only works alongside its parent.

    Args:
        scopes: Scopes; unknown ones are dropped.

    Returns:
        list[str]: The scopes and their parents, parents before their children.
    """
    granted: set[str] = set()
    for scope in scopes:
        while scope in SCOPE_DESCRIPTIONS and scope not in granted:
            granted.add(scope)
            scope = SCOPE_PARENTS.get(scope, "")
    return [scope for scope in ALL_SCOPES if scope in granted]


def parse_scopes(scope: str | None) -> list[str]:
    """Split a space-separated scope string into known scopes and their parents.

    Args:
        scope: Scope string from an OAuth request.

    Returns:
        list[str]: Known scopes and their parents, parents before their children.
    """
    if not scope:
        return []
    return with_parents(scope.split(" "))
