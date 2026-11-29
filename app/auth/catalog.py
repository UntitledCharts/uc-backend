from collections.abc import Iterable
from typing import Literal

StaffPermission = Literal[
    "chart.visibility",
    "chart.delete",
    "chart.restore",
    "chart.hard_delete",
    "chart.view_hidden",
    "chart.tier",
    "chart.review",
    "chart.metadata",
    "comment.delete",
    "leaderboard.delete",
    "notification.send",
    "staff.log",
    "account.ban",
    "account.delete",
    "staff.manage",
    "badge.manage",
    "account.hard_delete",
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
        "staff.log",
    }
)

ADMIN_PERMISSIONS: frozenset[str] = MOD_PERMISSIONS | frozenset(
    {"account.ban", "account.delete", "staff.manage", "badge.manage"}
)

SUPERADMIN_PERMISSIONS: frozenset[str] = frozenset({"chart.hard_delete", "account.hard_delete"})

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "role.superadmin": ADMIN_PERMISSIONS | SUPERADMIN_PERMISSIONS | frozenset({"role.admin"}),
    "role.admin": ADMIN_PERMISSIONS | frozenset({"role.mod"}),
    "role.mod": MOD_PERMISSIONS,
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
    """Expand roles into the permissions they include.

    Args:
        permissions: Permissions granted to an account.

    Returns:
        frozenset[str]: The granted permissions plus everything their roles include.
    """
    held = set(permissions)
    pending = [role for role in held if role in ROLE_PERMISSIONS]
    while pending:
        for included in ROLE_PERMISSIONS[pending.pop()]:
            if included not in held:
                held.add(included)
                if included in ROLE_PERMISSIONS:
                    pending.append(included)
    return frozenset(held)


def including_role(permission: str, granted: Iterable[str]) -> str | None:
    """Find the granted role that includes a permission.

    Args:
        permission: The permission.
        granted: Permissions granted to an account.

    Returns:
        str | None: The outermost granted role including it, None when no role does.
    """
    for role in ROLE_PERMISSIONS:
        if role in granted and role != permission and permission in effective_permissions([role]):
            return role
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
    "chart:collaborate",
    "comment:write",
    "leaderboard:delete",
    "notifications:read",
    "notifications:write",
    "user:read",
    "user:edit",
]

SCOPE_DESCRIPTIONS: dict[str, str] = {
    "chart:read": "List and open all of your charts, including the unlisted and private ones.",
    "chart:upload": "Upload new charts as you.",
    "chart:edit": "Replace the files (chart, audio, jacket, background, preview) of your charts.",
    "chart:metadata": "Edit the metadata (title, artists, tags, rating, description) of your charts.",
    "chart:visibility": "Publish, unlist, or hide your charts, and schedule them to publish.",
    "chart:delete": "Delete your charts.",
    "chart:like": "Like and unlike charts as you.",
    "chart:collaborate": "Manage chart collaborators and answer collaboration invites as you.",
    "comment:write": "Post and delete your comments.",
    "leaderboard:delete": "Delete your leaderboard records.",
    "notifications:read": "Read your notifications.",
    "notifications:write": "Mark your notifications read or unread and delete them.",
    "user:read": "Read your account information.",
    "user:edit": "Change your avatar, banner and profile description.",
}

ALL_SCOPES: tuple[str, ...] = tuple(SCOPE_DESCRIPTIONS)


def parse_scopes(scope: str | None) -> list[str]:
    """Split a space-separated scope string, keeping known scopes only.

    Args:
        scope: Scope string from an OAuth request.

    Returns:
        list[str]: Known scopes in request order without duplicates.
    """
    if not scope:
        return []
    return list(dict.fromkeys(item for item in scope.split(" ") if item in SCOPE_DESCRIPTIONS))
