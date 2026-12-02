"""Read bed types from both legacy and multi-bed Core snapshots."""


def snapshot_bed_type(snapshot):
    snapshot = snapshot or {}
    if snapshot.get('bed_type'):
        return snapshot['bed_type']
    for bed in snapshot.get('beds', []) or []:
        if isinstance(bed, dict):
            if bed.get('bed_type'):
                return bed['bed_type']
            if bed.get('name'):
                return bed
    return None
