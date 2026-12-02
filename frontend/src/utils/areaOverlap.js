// Whether two collection areas overlap, so a new or reshaped area can't take in another's water.
// The same rules as backend/troid_api/overlap.py, which refuses an overlapping area too: their
// edges cross, or one lies inside the other. Touching along a shared edge is allowed, so areas
// can be drawn side by side. Points are [lat, lng]; areas are small, so they're treated as flat.

function edges(points, closed) {
  const pairs = points.slice(1).map((p, i) => [points[i], p]);
  if (closed && points.length >= 3) pairs.push([points[points.length - 1], points[0]]);
  return pairs;
}

/** Positive for a left turn a→b→c, negative for a right turn, 0 when in line. */
const turn = (a, b, c) => (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]);
const opposite = (x, y) => (x > 0 && y < 0) || (x < 0 && y > 0);

/** The two segments cross each other (not merely touch or run along each other). */
function cross(p1, p2, q1, q2) {
  return opposite(turn(q1, q2, p1), turn(q1, q2, p2)) && opposite(turn(p1, p2, q1), turn(p1, p2, q2));
}

function onSegment(p, a, b) {
  return turn(a, b, p) === 0
    && Math.min(a[0], b[0]) <= p[0] && p[0] <= Math.max(a[0], b[0])
    && Math.min(a[1], b[1]) <= p[1] && p[1] <= Math.max(a[1], b[1]);
}

/** Inside the polygon and not on its edge. */
function strictlyInside(point, ring) {
  if (edges(ring, true).some(([a, b]) => onSegment(point, a, b))) return false;
  const [lat, lng] = point;
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const [latI, lngI] = ring[i];
    const [latJ, lngJ] = ring[j];
    if ((latI > lat) !== (latJ > lat) && lng < ((lngJ - lngI) * (lat - latI)) / (latJ - latI) + lngI) inside = !inside;
  }
  return inside;
}

function bounds(points) {
  const lats = points.map((p) => p[0]);
  const lngs = points.map((p) => p[1]);
  return [Math.min(...lats), Math.max(...lats), Math.min(...lngs), Math.max(...lngs)];
}

const usable = (points, closed) => Array.isArray(points) && points.length >= (closed ? 3 : 2);

export function shapesOverlap(aPoints, aClosed, bPoints, bClosed) {
  if (!usable(aPoints, aClosed) || !usable(bPoints, bClosed)) return false;
  const [aLat0, aLat1, aLng0, aLng1] = bounds(aPoints);
  const [bLat0, bLat1, bLng0, bLng1] = bounds(bPoints);
  if (aLat1 < bLat0 || bLat1 < aLat0 || aLng1 < bLng0 || bLng1 < aLng0) return false;
  const aEdges = edges(aPoints, aClosed);
  const bEdges = edges(bPoints, bClosed);
  if (aEdges.some(([p1, p2]) => bEdges.some(([q1, q2]) => cross(p1, p2, q1, q2)))) return true;
  // No edges cross, so one may still lie wholly inside the other.
  for (const [ring, ringClosed, other, otherClosed] of [
    [aPoints, aClosed, bPoints, bClosed],
    [bPoints, bClosed, aPoints, aClosed],
  ]) {
    if (!ringClosed) continue;
    if (other.some((p) => strictlyInside(p, ring))) return true;
    // A polygon drawn exactly over another has every point on the other's edge: its middle
    // (and, for a line, the middle of each stretch) still falls inside.
    const probes = edges(other, otherClosed).map(([p, q]) => [(p[0] + q[0]) / 2, (p[1] + q[1]) / 2]);
    if (otherClosed) {
      probes.push([other.reduce((s, p) => s + p[0], 0) / other.length, other.reduce((s, p) => s + p[1], 0) / other.length]);
    }
    if (probes.some((p) => strictlyInside(p, ring))) return true;
  }
  return false;
}

/**
 * The first of `areas` the shape overlaps, or null. `areas` may be raw from the API or mapped
 * (utils/collectionAreaInfo mapArea); archived ones and `exceptId` (the area being edited) are skipped.
 */
export function overlappingArea(points, closed, areas, exceptId = null) {
  return areas.find((a) =>
    a.id !== exceptId && !a.archived && a.status !== "declined" && shapesOverlap(points, closed, a.points, a.closed !== false)
  ) || null;
}
