// Heatmap points, and what the heat's colours mean, for every heatmap (components/MapLayers).
// Each robot report is a point whose heat is the items it found (the API's `weight`).

// The tighter heat of one collection area's own maps (its heatmap toggle, its monthly history and
// condition report), where its reports lie close together. It has only a few spots, so its scale
// leaves no room for overlapping stretches (MapLayers heatScale): its busiest spot shows red.
export const AREA_HEAT = { radius: 22, blur: 18, overlap: 1 };

/**
 * [lat, lng, items] for each report. Comparing periods, `perCleanups` is the period's number of
 * cleanups: the heat is then the items per cleanup, so a period with more cleanups doesn't look
 * dirtier only for having had more of them (as hotspots are decided: bags per cleanup).
 */
export function heatPoints(detections, perCleanups = 1) {
  const n = Math.max(1, Number(perCleanups) || 1);
  return (detections || []).map((d) => [d.latitude, d.longitude, (d.weight ?? d.trash_count ?? 1) / n]);
}

const roundItems = (n) => (n >= 10 ? Math.round(n) : Math.round(n * 10) / 10);

/**
 * The legend's words for what red means at the map's scale (MapLayers' onScale gives `items` and
 * `metres`): "Red: about 12+ items within ~80 m". `perCleanup` when the heat is per cleanup.
 */
export function heatScaleText(scale, perCleanup = false) {
  if (!scale || !Number.isFinite(scale.items) || scale.items <= 0) return "";
  const metres = scale.metres >= 100 ? Math.round(scale.metres / 10) * 10 : Math.max(5, Math.round(scale.metres / 5) * 5);
  return `Red: about ${roundItems(scale.items).toLocaleString()}+ items${perCleanup ? " per cleanup" : ""} within ~${metres.toLocaleString()} m`;
}
