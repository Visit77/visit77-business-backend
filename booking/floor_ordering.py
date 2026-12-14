import re


def floor_sort_key(value):
    label = str(value or '').strip().casefold()
    compact = re.sub(r'[\s_-]+', '', label)
    if compact in {'g', 'gf', 'ground', 'groundfloor', '0'}:
        return (0, 0, label)
    if re.fullmatch(r'b\d+', compact):
        return (0, -int(compact[1:]), label)
    match = re.fullmatch(r'(?:floor\s*)?(-?\d+)(?:st|nd|rd|th)?(?:\s*(?:floor|f))?', label)
    if match:
        return (0, int(match.group(1)), label)
    return (1 if label else 2, 0, label)
