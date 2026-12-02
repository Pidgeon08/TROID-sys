"""Whether two collection areas overlap, so a new or reshaped area can't take in another's water.

An area is a filled polygon (closed) or a line along a narrow waterway (open), as [lat, lng]
points. Two shapes overlap when their edges cross or one lies inside the other (a polygon around
part of a line, or a polygon around another). Touching along a shared edge is allowed, so areas
can be drawn side by side. Areas are small, so lat/lng are treated as flat coordinates; only
the sign of each turn matters. frontend/src/utils/areaOverlap.js does the same in the browser.
"""


def _edges(points, closed):
    pts = [tuple(p) for p in points]
    pairs = list(zip(pts, pts[1:]))
    if closed and len(pts) >= 3:
        pairs.append((pts[-1], pts[0]))
    return pairs


def _turn(a, b, c):
    """Positive for a left turn a→b→c, negative for a right turn, 0 when in line."""
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _cross(p1, p2, q1, q2):
    """The two segments cross each other (not merely touch or run along each other)."""
    d1, d2 = _turn(q1, q2, p1), _turn(q1, q2, p2)
    d3, d4 = _turn(p1, p2, q1), _turn(p1, p2, q2)
    return ((d1 > 0 > d2) or (d1 < 0 < d2)) and ((d3 > 0 > d4) or (d3 < 0 < d4))


def _on_segment(p, a, b):
    return (_turn(a, b, p) == 0 and min(a[0], b[0]) <= p[0] <= max(a[0], b[0])
            and min(a[1], b[1]) <= p[1] <= max(a[1], b[1]))


def _strictly_inside(point, ring):
    """Inside the polygon and not on its edge."""
    if any(_on_segment(point, a, b) for a, b in _edges(ring, True)):
        return False
    lat, lng = point
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        (lat_i, lng_i), (lat_j, lng_j) = ring[i], ring[j]
        if (lat_i > lat) != (lat_j > lat) and lng < (lng_j - lng_i) * (lat - lat_i) / (lat_j - lat_i) + lng_i:
            inside = not inside
        j = i
    return inside


def _bounds(points):
    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    return min(lats), max(lats), min(lngs), max(lngs)


def _usable(points, closed):
    return isinstance(points, list) and len(points) >= (3 if closed else 2)


def shapes_overlap(a_points, a_closed, b_points, b_closed):
    if not (_usable(a_points, a_closed) and _usable(b_points, b_closed)):
        return False
    a_lat0, a_lat1, a_lng0, a_lng1 = _bounds(a_points)
    b_lat0, b_lat1, b_lng0, b_lng1 = _bounds(b_points)
    if a_lat1 < b_lat0 or b_lat1 < a_lat0 or a_lng1 < b_lng0 or b_lng1 < a_lng0:
        return False
    a_edges, b_edges = _edges(a_points, a_closed), _edges(b_points, b_closed)
    if any(_cross(p1, p2, q1, q2) for p1, p2 in a_edges for q1, q2 in b_edges):
        return True
    # No edges cross, so one may still lie wholly inside the other.
    for (ring, ring_closed), (other, other_closed) in (((a_points, a_closed), (b_points, b_closed)),
                                                      ((b_points, b_closed), (a_points, a_closed))):
        if not ring_closed:
            continue
        if any(_strictly_inside(p, ring) for p in other):
            return True
        # A polygon drawn exactly over another has every point on the other's edge: its middle
        # (and, for a line, the middle of each stretch) still falls inside.
        probes = [(sum(p[0] for p in other) / len(other), sum(p[1] for p in other) / len(other))] if other_closed else []
        probes += [((p[0] + q[0]) / 2, (p[1] + q[1]) / 2) for p, q in _edges(other, other_closed)]
        if any(_strictly_inside(p, ring) for p in probes):
            return True
    return False


def overlapping_area(points, closed, areas):
    """The first of `areas` (CollectionArea objects) the shape overlaps, or None."""
    for area in areas:
        if shapes_overlap(points, closed, area.points, area.closed):
            return area
    return None
