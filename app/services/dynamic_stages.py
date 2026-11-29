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


def _field(entity: dict[str, Any], name: str, key: str) -> Any:
    """Read one data field of an entity.

    Args:
        entity: A level data entity.
        name: Field name.
        key: ``value`` or ``ref``.

    Returns:
        Any: The field's value or reference, None when it's left out.
    """
    data = entity.get("data")
    if isinstance(data, list):
        for field in data:
            if isinstance(field, dict) and field.get("name") == name:
                return field.get(key)
    return None


def _mask_beats(stage: dict[str, Any], named: dict[str, dict[str, Any]]) -> list[float]:
    """Collect a stage's mask change beats by following its event chain, as the engine does.

    Args:
        stage: A Stage entity.
        named: Entities by name.

    Returns:
        list[float]: The beats, empty when the stage has no mask changes.
    """
    beats: list[float] = []
    seen: set[str] = set()
    ref = _field(stage, "firstMaskChange", "ref")
    while isinstance(ref, str) and ref in named and ref not in seen:
        seen.add(ref)
        beats.append(_values(named[ref]).get("#BEAT", 0))
        ref = _field(named[ref], "next", "ref")
    return beats


def _hides_stage(
    from_start: bool, until_end: bool, mask_beats: list[float], last_note_beat: float
) -> bool:
    """Check whether a stage goes undrawn for part of the level, as the engine draws it.

    Without ``fromStart`` a stage is drawn from its first mask change, and without ``untilEnd``
    until its last one, so it is missing before or after them.

    Args:
        from_start: The stage's ``fromStart``, false when left out like the engine reads it.
        until_end: The stage's ``untilEnd``, false when left out.
        mask_beats: Beats of the stage's mask changes.
        last_note_beat: Beat of the level's last note.

    Returns:
        bool: True when the stage is missing at the level start or before the last note.
    """
    if not from_start and (not mask_beats or min(mask_beats) > EPSILON):
        return True
    return not until_end and (not mask_beats or max(mask_beats) < last_note_beat - EPSILON)


def uses_dynamic_stages(level_data: Any) -> bool:
    """Check whether next_sekai level data uses dynamic stage features.

    Args:
        level_data: Parsed level data.

    Returns:
        bool: True when a camera or stage event changes something, a note uses a dynamic stage
            field, or a stage goes undrawn for part of the level. A note's ``stage`` reference
            alone doesn't count.
    """
    if not isinstance(level_data, dict):
        return False
    entities = level_data.get("entities")
    if not isinstance(entities, list):
        return False
    stages: list[dict[str, Any]] = []
    named: dict[str, dict[str, Any]] = {}
    last_note_beat = 0.0
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        name = entity.get("name")
        if isinstance(name, str):
            named[name] = entity
        archetype = entity.get("archetype")
        if not isinstance(archetype, str):
            continue
        if archetype in UNCHANGED_EVENTS:
            if _event_changes_stage(archetype, _values(entity)):
                return True
        elif archetype == "Stage":
            stages.append(entity)
        elif archetype.endswith("Note"):
            values = _values(entity)
            if _note_changes_stage(values):
                return True
            last_note_beat = max(last_note_beat, values.get("#BEAT", 0))
    return any(
        _hides_stage(
            bool(_field(stage, "fromStart", "value")),
            bool(_field(stage, "untilEnd", "value")),
            _mask_beats(stage, named),
            last_note_beat,
        )
        for stage in stages
    )
