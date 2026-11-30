from typing import Any

from app.database import account_settings as settings_db
from app.database import notifications as notifications_db
from app.database.core import Connection
from app.notifications import OPTIONAL_TEMPLATES, TEMPLATE_SEVERITY, NotificationTemplate


async def send(
    connection: Connection,
    actor_id: str | None,
    recipient_id: str | None,
    template: NotificationTemplate,
    params: dict[str, Any],
) -> None:
    """Notify someone of something done to their account or content.

    Nothing is sent when they did it themselves, or when they turned the template off in their
    notification settings.

    Args:
        connection: Database connection.
        actor_id: Who did it, None for the admin key or a script.
        recipient_id: Who to notify.
        template: Template key clients render.
        params: Values the template fills in.
    """
    if recipient_id is None or recipient_id == actor_id:
        return
    if template in OPTIONAL_TEMPLATES:
        settings = await settings_db.get_settings(connection, recipient_id)
        if not settings.notifications.get(template, True):
            return
    await notifications_db.create_notification(
        connection, recipient_id, TEMPLATE_SEVERITY[template], template=template, params=params
    )
