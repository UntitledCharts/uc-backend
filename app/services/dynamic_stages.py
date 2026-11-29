from typing import Any

EPSILON = 1e-6

UNCHANGED_EVENTS: dict[str, dict[str, float]] = {
    "CameraChange": {
        "lane": 0,
        "size": 6,
        "zoom": 1,
        "zoomTargetLane": 0,
        "zoomTargetY": 0,
        "zoomVerticalAlign": 0,
        "rotate": 0,
        "stageTilt": 1,
    },
    "StageMaskChange": {"lane": 0, "size": 6, "maskNotes": 0},
    "StagePivotChange": {
        "lane": 0,
        "divisionSize": 2,
        "divisionParity": 0,
        "yOffset": 0,
        "yBeatOffset": 0,
    },
    "StageStyleChange": {
        "laneColor": 0,
        "judgeLineColor": 5,
        "judgeLineStyle": 0,
        "leftBorderStyle": 0,
        "rightBorderStyle": 0,
        "fullWidth": 0,
        "alpha": 1,
        "laneAlpha": 1,
        "judgeLineAlpha": 1,
        "divisionLineAlpha": 1,
        "noteAlpha": 1,
    },
    "StageTransformChange": {
        "rotate": 0,
        "xLaneTranslate": 0,
        "yLaneTranslate": 0,
        "elevation": 0,
        "anchor": 0,
    },
}

ENGINE_DEFAULTS: dict[str, dict[str, float]] = {
    "CameraChange": {"zoom": 1, "stageTilt": 1},
    "StageStyleChange": {"alpha": 1, "divisionLineAlpha": 1, "noteAlpha": 1},
}

NOTE_FIELDS_AT_ZERO = ("elevation", "style", "segmentPresentation", "segmentThroughJudgeLine")
NOTE_GUIDE_LAYERS = (0, 1)


def _values(entity: dict[str, Any]) -> dict[str, float]:
    """Read an entity's numeric data fields.

    Args:
        entity: A level data entity.

    Returns:
        dict[str, float]: Field values by name; references and text are left out.
    """
    values: dict[str, float] = {}
    data = entity.get("data")
    if not isinstance(data, list):
        return values
    for field in data:
        if not isinstance(field, dict):
            continue
        name, value = field.get("name"), field.get("value")
        if isinstance(name, str) and isinstance(value, int | float) and not isinstance(value, bool):
            values[name] = float(value)
    return values


def _event_changes_stage(archetype: str, values: dict[str, float]) -> bool:
    """Check whether a camera or stage event differs from the normal stage.

    Args:
        archetype: The event's archetype.
        values: The event's numeric fields.

    Returns:
        bool: True when any field, or its engine default when left out, isn't the normal stage's.
    """
    defaults = ENGINE_DEFAULTS.get(archetype, {})
    for name, unchanged in UNCHANGED_EVENTS[archetype].items():
        value = values.get(name, defaults.get(name, 0))
        if abs(value - unchanged) > EPSILON:
            return True
    return False


def _note_changes_stage(values: dict[str, float]) -> bool:
    """Check whether a note uses a field that only dynamic stages draw.

    Args:
        values: The note's numeric fields.

    Returns:
        bool: True for elevation, colour style, full-screen or through-judge-line connectors, or a
            guide drawn under or over everything.
    """
    if any(abs(values.get(name, 0)) > EPSILON for name in NOTE_FIELDS_AT_ZERO):
        return True
    return values.get("segmentLayer", 0) not in NOTE_GUIDE_LAYERS


def uses_dynamic_stages(level_data: Any) -> bool:
    """Check whether next_sekai level data uses dynamic stage features.

    Args:
        level_data: Parsed level data.

    Returns:
        bool: True when a camera or stage event changes something, or a note uses a dynamic stage
            field. A note's ``stage`` reference alone doesn't count.
    """
    if not isinstance(level_data, dict):
        return False
    entities = level_data.get("entities")
    if not isinstance(entities, list):
        return False
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        archetype = entity.get("archetype")
        if not isinstance(archetype, str):
            continue
        if archetype in UNCHANGED_EVENTS:
            if _event_changes_stage(archetype, _values(entity)):
                return True
        elif archetype.endswith("Note") and _note_changes_stage(_values(entity)):
            return True
    return False
