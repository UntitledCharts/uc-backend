import json
import zipfile
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from app.errors import ApiError, bad_request
from app.services.conversion import ConversionError, inflate_limited

ResourceKind = Literal["engine", "skin", "particle", "effect", "background"]
RESOURCE_KINDS: tuple[ResourceKind, ...] = ("engine", "skin", "particle", "effect", "background")
BUILTIN_BACKGROUND = "PLEASE-SELECT"
# engines only come from the repo, as official resources
USER_KINDS: frozenset[ResourceKind] = frozenset({"skin", "particle", "effect"})

FileFormat = Literal["png", "gzip_json", "zip", "any"]
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CONTENT_TYPES: dict[FileFormat, str] = {
    "png": "image/png",
    "gzip_json": "application/gzip",
    "zip": "application/zip",
    "any": "application/octet-stream",
}


@dataclass(frozen=True)
class FileSlot:
    """One file a resource kind carries.

    Attributes:
        name: Sonolus item field, also the key in a resource's files.
        field: Multipart form field it's uploaded in.
        repo: File name in the repo's resources folder.
        format: What the file must be.
        required: Whether every resource of the kind has it.
    """

    name: str
    field: str
    repo: str
    format: FileFormat
    required: bool = True


THUMBNAIL = FileSlot("thumbnail", "thumbnail", "thumbnail.png", "png")
DATA = FileSlot("data", "data", "data", "gzip_json")
TEXTURE = FileSlot("texture", "texture", "texture", "png")
SLOTS: dict[ResourceKind, tuple[FileSlot, ...]] = {
    "engine": (
        THUMBNAIL,
        FileSlot("playData", "play_data", "EnginePlayData", "gzip_json"),
        FileSlot("watchData", "watch_data", "EngineWatchData", "gzip_json"),
        FileSlot("previewData", "preview_data", "EnginePreviewData", "gzip_json"),
        FileSlot("tutorialData", "tutorial_data", "EngineTutorialData", "gzip_json"),
        FileSlot("configuration", "configuration", "EngineConfiguration", "gzip_json"),
        FileSlot("rom", "rom", "EngineRom", "any", required=False),
    ),
    "background": (
        THUMBNAIL,
        DATA,
        FileSlot("image", "image", "image.png", "png"),
        FileSlot("configuration", "configuration", "configuration.json.gz", "gzip_json"),
    ),
    "skin": (THUMBNAIL, DATA, TEXTURE),
    "particle": (THUMBNAIL, DATA, TEXTURE),
    "effect": (THUMBNAIL, DATA, FileSlot("audio", "audio", "audio", "zip")),
}


class _Settings(BaseModel):
    """Kind-specific settings, only official resources set them."""

    model_config = ConfigDict(extra="forbid")


class EngineSettings(_Settings):
    """How the Sonolus server uses an engine.

    Attributes:
        skin: Official skin name it uses.
        skin_locales: Official skin name per locale code, when a locale wants another one.
        effect: Official effect name it uses.
        particle: Official particle name it uses.
        background: Official background or the built-in Sonolus background.
        sort_order: Position in engine lists, lower first, None for last.
        is_default: Whether levels use this engine by default.
        can_be_ranked: Whether replays on it count for leaderboards.
        unrankable_options: Options that must stay at their default for a ranked replay.
        standard_rankable_options: Standard options that may change on a ranked replay.
        config_overrides: Option fields replaced in the configuration, keyed by option name.
    """

    skin: str
    skin_locales: dict[str, str] = {}
    effect: str
    particle: str
    background: str
    sort_order: float | None = None
    is_default: bool = False
    can_be_ranked: bool = False
    unrankable_options: list[str] = []
    standard_rankable_options: list[str] = []
    config_overrides: dict[str, dict[str, Any]] = {}


class SkinSettings(_Settings):
    """How the Sonolus server uses a skin.

    Attributes:
        engines: Engine names it's meant for, empty for any.
        themes: Theme names it offers in the default skin option.
        locale: Locale code it's meant for, None for any.
    """

    engines: list[str] = []
    themes: list[str] = []
    locale: str | None = None


class ParticleSettings(_Settings):
    """How the Sonolus server uses a particle.

    Attributes:
        engine_specific: Whether it's left out of the default particle option.
    """

    engine_specific: bool = False


class EffectSettings(_Settings):
    """Effects have no settings yet."""


SETTINGS: dict[ResourceKind, type[_Settings]] = {
    "engine": EngineSettings,
    "skin": SkinSettings,
    "particle": ParticleSettings,
    "effect": EffectSettings,
    "background": _Settings,
}


def parse_settings(kind: ResourceKind, value: dict[str, Any]) -> dict[str, Any]:
    """Check a kind's settings and fill in their defaults.

    Args:
        kind: Resource kind.
        value: Submitted settings.

    Returns:
        dict[str, Any]: The settings with every field.
    """
    try:
        return SETTINGS[kind].model_validate(value).model_dump()
    except ValidationError:
        raise bad_request("error.resource.invalid_settings", kind=kind) from None


def default_settings(kind: ResourceKind) -> dict[str, Any]:
    """Settings of a resource nobody configured, as user uploads have.

    Args:
        kind: Resource kind, never an engine.

    Returns:
        dict[str, Any]: The default settings.
    """
    return SETTINGS[kind]().model_dump()


def engine_references(settings: dict[str, Any]) -> list[tuple[ResourceKind, str]]:
    """List the official resources an engine's settings point at.

    Args:
        settings: Engine settings.

    Returns:
        list[tuple[ResourceKind, str]]: Kind and name of each, the per-locale skins included.
    """
    skins = {settings["skin"], *settings.get("skin_locales", {}).values()}
    references: list[tuple[ResourceKind, str]] = [
        *(("skin", name) for name in sorted(skins)),
        ("effect", settings["effect"]),
        ("particle", settings["particle"]),
    ]
    if settings["background"] != BUILTIN_BACKGROUND:
        references.append(("background", settings["background"]))
    return references


def check_file(slot: FileSlot, data: bytes, max_decompressed: int) -> None:
    """Refuse a file that isn't what its slot needs.

    Args:
        slot: The slot it's uploaded into.
        data: File contents.
        max_decompressed: Largest unpacked size of gzip JSON files.
    """
    invalid = bad_request("error.resource.invalid_file", field=slot.field, format=slot.format)
    match slot.format:
        case "png":
            if not data.startswith(PNG_MAGIC):
                raise invalid
        case "zip":
            try:
                with zipfile.ZipFile(BytesIO(data)) as archive:
                    archive.infolist()
            except zipfile.BadZipFile:
                raise invalid from None
        case "gzip_json":
            try:
                unpacked = inflate_limited(data, max_decompressed)
            except ConversionError as error:
                raise ApiError(
                    error.status, error.code, {**error.params, "field": slot.field}
                ) from None
            try:
                parsed = json.loads(unpacked)
            except ValueError:
                raise invalid from None
            if not isinstance(parsed, dict):
                raise invalid
        case "any":
            pass
