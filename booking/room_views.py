"""Normalize room view snapshots from Core's physical rooms and room types."""


def snapshot_room_views(snapshot):
    snapshot = snapshot or {}
    views = snapshot.get("room_views") or []
    if views:
        return views
    view = snapshot.get("room_view") or snapshot.get("view")
    if view:
        return [view]
    return [option["room_view"] for option in snapshot.get("view_options", []) or []
            if isinstance(option, dict) and option.get("room_view")]
