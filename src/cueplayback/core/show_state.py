"""JSON snapshots of the show for the web views and the REST API.

Built from the show document and the engine's public API only, so they can be
produced (and tested) without any window.
"""

from __future__ import annotations

from typing import Any

from cueplayback.core.cue_model import CueType, Show


def _num(value: float | None, digits: int = 3) -> float | None:
    return None if value is None else round(float(value), digits)


def _cue_ref(show: Show, cue: Any) -> dict[str, Any] | None:
    if cue is None:
        return None
    return {"id": cue.id, "number": show.cues.number_of(cue.id), "name": cue.name,
            "type": cue.cue_type.value, "group": cue.group, "duration": _num(cue.duration)}


def state_label(st: Any) -> str:
    if not st.active:
        return "Idle"
    if st.panic:
        return "Panic — fading to black"
    if st.loading:
        return "Loading"
    if st.paused:
        return "Paused"
    return "Looping" if st.looping else "Playing"


def build_state(show: Show, engine: Any, instance_id: str | None = None) -> dict[str, Any]:
    """Current on-air state: the primary (most recently fired) group plus every group."""
    st = engine.status()
    cues = show.cues
    current = cues.get(st.cue_id) if st.active else None
    standby = cues.standby_cue
    groups = []
    on_air: list[str] = []
    for g in show.groups:
        gs = engine.group_status(g.id)
        if gs.active and gs.cue_id:
            on_air.append(gs.cue_id)
        groups.append({"id": g.id, "name": g.name or f"Group {g.id}", "color": g.color, "active": gs.active,
                       "paused": gs.paused, "cue_id": gs.cue_id if gs.active else None,
                       "cue_name": gs.cue_name if gs.active else "", "remaining": _num(gs.remaining)})
    return {
        "instance": {"id": instance_id or show.instance_slug, "name": show.instance_name},
        "show": show.name,
        "active": st.active,
        "paused": st.paused,
        "loading": st.loading,
        "looping": st.looping,
        "panic": st.panic,
        "state_label": state_label(st),
        "cue": _cue_ref(show, current) or ({"id": st.cue_id, "number": None, "name": st.cue_name,
                                            "type": st.cue_type.value if st.cue_type else None,
                                            "group": None, "duration": _num(st.duration)} if st.active else None),
        "elapsed": _num(st.elapsed),
        "remaining": _num(st.remaining),
        "duration": _num(st.duration),
        "progress": _num(st.progress, 4),
        "speed": st.speed,
        "next": _cue_ref(show, standby),
        "standby_id": standby.id if standby is not None else None,
        "on_air": on_air,
        "groups": groups,
    }


def build_cues(show: Show) -> list[dict[str, Any]]:
    """The read-only cue sheet (separators included, numbered like the console)."""
    out = []
    for cue in show.cues:
        sep = cue.cue_type is CueType.SEPARATOR
        group = show.group(cue.group)
        out.append({
            "id": cue.id,
            "number": None if sep else show.cues.number_of(cue.id),
            "name": cue.name,
            "type": cue.cue_type.value,
            "separator": sep,
            "duration": _num(cue.duration),
            "group": cue.group,
            "group_color": group.color,
            "follow": cue.follow_label(show.cues),
            "state": cue.state.value,
            "notes": cue.notes,
        })
    return out
