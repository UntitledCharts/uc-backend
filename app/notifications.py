from typing import Literal

Severity = Literal["critical", "important", "moderate", "informational"]
NotificationTemplate = Literal[
    "account_banned",
    "chart_deleted",
    "chart_visibility",
    "comment_deleted",
    "replay_deleted",
    "chart_metadata",
    "staff_pick",
    "collaboration_invite",
    "collaboration_accepted",
    "collaboration_permissions",
    "collaboration_removed",
    "ownership_offer",
    "ownership_accepted",
    "chart_comment",
    "comment_reply",
    "new_follower",
    "followed_published",
    "followed_scheduled",
    "report_sent",
    "report_dismissed",
    "report_resolved",
]

SEVERITIES: tuple[Severity, ...] = ("critical", "important", "moderate", "informational")

TEMPLATE_SEVERITY: dict[NotificationTemplate, Severity] = {
    "account_banned": "critical",
    "chart_deleted": "critical",
    "chart_visibility": "critical",
    "comment_deleted": "critical",
    "replay_deleted": "critical",
    "chart_metadata": "moderate",
    "staff_pick": "moderate",
    "collaboration_invite": "moderate",
    "collaboration_accepted": "moderate",
    "collaboration_permissions": "moderate",
    "collaboration_removed": "moderate",
    "ownership_offer": "moderate",
    "ownership_accepted": "moderate",
    "chart_comment": "informational",
    "comment_reply": "informational",
    "new_follower": "informational",
    "followed_published": "informational",
    "followed_scheduled": "informational",
    "report_sent": "informational",
    "report_dismissed": "informational",
    "report_resolved": "informational",
}

REPORT_TEMPLATES: frozenset[NotificationTemplate] = frozenset(
    {"report_sent", "report_dismissed", "report_resolved"}
)

SOCIAL_TEMPLATES: frozenset[NotificationTemplate] = frozenset(
    {"new_follower", "followed_published", "followed_scheduled"}
)

COMMENT_TEMPLATES: frozenset[NotificationTemplate] = frozenset({"chart_comment", "comment_reply"})

COLLABORATION_TEMPLATES: frozenset[NotificationTemplate] = frozenset(
    {"collaboration_accepted", "collaboration_permissions", "collaboration_removed"}
)

OPTIONAL_TEMPLATES: frozenset[NotificationTemplate] = (
    REPORT_TEMPLATES | SOCIAL_TEMPLATES | COMMENT_TEMPLATES | COLLABORATION_TEMPLATES
)

CHART_TEMPLATES: frozenset[NotificationTemplate] = frozenset(
    {"chart_comment", "comment_reply", "collaboration_accepted", "collaboration_permissions"}
)

GROUPED_TEMPLATES: frozenset[NotificationTemplate] = frozenset(
    {"chart_comment", "comment_reply", "new_follower"}
)

# must match the predicate of idx_notifications_social_age
RETENTION_TEMPLATES: frozenset[NotificationTemplate] = SOCIAL_TEMPLATES | COMMENT_TEMPLATES

NotificationKind = Literal["charts", "comments", "social", "account", "staff"]

KIND_TEMPLATES: dict[NotificationKind, frozenset[NotificationTemplate]] = {
    "charts": frozenset({"chart_deleted", "chart_visibility", "chart_metadata", "staff_pick"}),
    "comments": frozenset[NotificationTemplate]({"comment_deleted", "replay_deleted"})
    | COMMENT_TEMPLATES,
    "social": SOCIAL_TEMPLATES,
    "account": frozenset[NotificationTemplate](
        {"account_banned", "collaboration_invite", "ownership_offer", "ownership_accepted"}
    )
    | COLLABORATION_TEMPLATES,
    "staff": REPORT_TEMPLATES,
}

GROUP_ACTORS_SHOWN = 3
GROUP_ACTORS_KEPT = 99
