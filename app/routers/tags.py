from fastapi import APIRouter

from app.models import schemas
from app.tags import official_tags

router = APIRouter(prefix="/v1/tags", tags=["tags"])


@router.get("", response_model=list[schemas.OfficialTagInfo])
async def list_tags() -> list[schemas.OfficialTagInfo]:
    """List the official tags charts can be given, with keys clients localize.

    Returns:
        list[schemas.OfficialTagInfo]: The tags, warning tags first, otherwise in tags.json order.
    """
    return [
        schemas.OfficialTagInfo(
            tag=tag.tag,
            name_key=tag.name_key,
            description_key=tag.description_key,
            manual=tag.manual,
            warning=tag.warning,
            exclusive_with=list(tag.exclusive_with),
            sonolus_server_translation=tag.sonolus_server_translation,
        )
        for tag in official_tags()
    ]
