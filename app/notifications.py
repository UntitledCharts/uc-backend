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
    "report_sent": "informational",
    "report_dismissed": "informational",
    "report_resolved": "informational",
}

REPORT_TEMPLATES: frozenset[NotificationTemplate] = frozenset(
    {"report_sent", "report_dismissed", "report_resolved"}
)

OPTIONAL_TEMPLATES: frozenset[NotificationTemplate] = REPORT_TEMPLATES

NotificationKind = Literal["charts", "comments", "account", "staff"]

KIND_TEMPLATES: dict[NotificationKind, frozenset[NotificationTemplate]] = {
    "charts": frozenset({"chart_deleted", "chart_visibility", "chart_metadata", "staff_pick"}),
    "comments": frozenset({"comment_deleted", "replay_deleted"}),
    "account": frozenset({"account_banned", "collaboration_invite"}),
    "staff": REPORT_TEMPLATES,
}
