// Map layers shared by the Heatmap page and the dashboards' hotspot maps.
import { useEffect, useMemo, useRef } from 'react';
import { useMap, Polyline, CircleMarker, Tooltip } from 'react-leaflet';
import L from 'leaflet';
import 'leaflet.heat';
import { trailRuns } from '../utils/coverage';
import { HEAT_GRADIENTS, PATH_COLORS, PATH_START, formatClock } from '../constants/mapLayers';

const HEAT_DEFAULTS = { radius: 35, blur: 25, maxZoom: 17 };
// Each spot's heat is scaled so this share of the busiest spots shows at full strength.
const HEAT_TOP_SHARE = 0.03;
// Spots overlap as they are blurred together, so a busy stretch reads hotter than one spot. Over a
// whole barangay or the city that leaves room for stretches; one area's own map (a few spots) sets
// its own `overlap` (1), so its busiest spot is red.
const HEAT_OVERLAP = 2.5;

/**
 * The heat that shows as "high" at the map's zoom: what the busiest few spots add up to, the way
 * Leaflet.heat adds points up (into cells half a radius wide, fainter when zoomed out). Without it a
 * fixed scale turns everywhere a robot passed often solid red, hiding where the trash gathered.
 */
function heatScale(map, points, { radius, maxZoom, overlap = HEAT_OVERLAP }) {
  const zoom = map.getZoom();
  const fade = 1 / 2 ** Math.max(0, Math.min(maxZoom - zoom, 12));
  const cell = radius / 2;
  const sums = new Map();
  for (const p of points) {
    const at = map.project([p[0], p[1]], zoom);
    const key = `${Math.floor(at.x / cell)},${Math.floor(at.y / cell)}`;
    sums.set(key, (sums.get(key) || 0) + (Number.isFinite(p[2]) ? p[2] : 1) * fade);
  }
  const values = [...sums.values()].sort((a, b) => a - b);
  if (values.length === 0) return 1;
  const busy = values[Math.min(values.length - 1, Math.floor(values.length * (1 - HEAT_TOP_SHARE)))];
  return Math.max(busy * overlap, 0.05);
}

/**
 * What full strength (red) stands for at the map's zoom, for the legend: `items` in one spot (the
 * scale undone of Leaflet.heat's zoomed-out fading) and how wide a spot is, in `metres`.
 */
function scaleMeaning(map, max, { radius, maxZoom }) {
  const zoom = map.getZoom();
  const fade = 1 / 2 ** Math.max(0, Math.min(maxZoom - zoom, 12));
  const lat = map.getCenter().lat;
  const metresPerPixel = (40075016.686 * Math.cos((lat * Math.PI) / 180)) / (256 * 2 ** zoom);
  return { items: max / fade, metres: radius * metresPerPixel };
}

/**
 * Leaflet.heat overlay. Waits until the map has a size so it never draws into a 0×0 canvas.
 * `options` overrides Leaflet.heat's (radius, blur, max); without a `max`, the scale follows the
 * data at each zoom (heatScale): of these `points`, or of `scaleWith` when given, so layers
 * compared with each other (two periods) share one scale and the same colour means the same heat.
 * `onScale({ items, metres })` hears what red stands for, whenever the scale changes.
 */
export function HeatmapLayer({ points, type, options, scaleWith, onScale }) {
  const map = useMap();
  // Kept in a ref so a new callback each render doesn't redraw the layer.
  const onScaleRef = useRef(onScale);
  useEffect(() => { onScaleRef.current = onScale; }, [onScale]);

  useEffect(() => {
    let heat;
    let timer;
    let valid = [];
    const settings = { ...HEAT_DEFAULTS, ...options };
    const scaleOf = () => {
      if (options?.max) return options.max;
      const basis = (scaleWith || []).filter((p) => Number.isFinite(p?.[0]) && Number.isFinite(p?.[1]));
      return heatScale(map, basis.length ? basis : valid, settings);
    };
    const rescale = () => {
      if (!heat) return;
      const max = scaleOf();
      if (!options?.max) heat.setOptions({ max });
      onScaleRef.current?.(scaleMeaning(map, max, settings));
    };
    const init = () => {
      const size = map.getSize();
      if (!size || size.x === 0 || size.y === 0) {
        timer = setTimeout(init, 50);
        return;
      }
      map.invalidateSize();
      valid = (points || []).filter((p) => Number.isFinite(p?.[0]) && Number.isFinite(p?.[1]) && !(p[0] === 0 && p[1] === 0));
      if (valid.length === 0) return;
      try {
        const max = scaleOf();
        heat = L.heatLayer(valid, {
          gradient: HEAT_GRADIENTS[type] || HEAT_GRADIENTS['Waste Density'],
          ...settings,
          max,
        }).addTo(map);
        onScaleRef.current?.(scaleMeaning(map, max, settings));
        map.on('zoomend', rescale);
      } catch (err) {
        console.error('Heatmap render error:', err);
      }
    };
    init();
    return () => {
      if (timer) clearTimeout(timer);
      map.off('zoomend', rescale);
      if (heat) {
        try { map.removeLayer(heat); } catch { /* map already gone */ }
      }
    };
  }, [map, points, type, options, scaleWith]);

  return null;
}

// A point no cleanup request claims: drawn on its own, joined to nothing.
const UNLINKED = '#94a3b8';

/**
 * Bot Pathing: each point the robot reported is a node. A cleanup request's points, per robot and
 * day, are joined in the order they were reported, one colour per such run; runs are never joined
 * to each other, and a point with no request stands alone in gray. A run starts with a green node
 * and ends with a larger node; hover a node for its request, time and count.
 */
export function PathLayer({ reports }) {
  const runs = useMemo(() => {
    let linked = 0;
    return trailRuns(reports).map((run) => ({ run, color: run.request ? PATH_COLORS[linked++ % PATH_COLORS.length] : UNLINKED }));
  }, [reports]);
  return runs.map(({ run, color }) => {
    const key = run.request ? `${run.request}-${run.boat}-${run.day}` : `none-${run.nodes[0].order}`;
    return <PathRun key={key} run={run} color={color} />;
  });
}

function PathRun({ run, color }) {
  const last = run.nodes.length - 1;
  const linked = Boolean(run.request);
  return (
    <>
      {linked && run.nodes.length > 1 && (
        <Polyline
          positions={run.nodes.map((n) => n.at)}
          pathOptions={{ color, weight: 3, opacity: 0.6, lineJoin: 'round' }}
          interactive={false}
        />
      )}
      {run.nodes.map((node, i) => {
        const isStart = linked && i === 0;
        const isEnd = linked && i === last && last > 0;
        const items = node.report.trash_count || 0;
        return (
          <CircleMarker
            key={`${node.order}-${i}`}
            center={node.at}
            radius={isStart || isEnd ? 7 : 5}
            pathOptions={{
              color: isStart ? PATH_START : color,
              weight: 2,
              fillColor: isStart ? PATH_START : isEnd || !linked ? color : '#ffffff',
              fillOpacity: 1,
            }}
          >
            <Tooltip direction="top" offset={[0, -6]}>
              <div className="text-[11px] leading-snug">
                <div className="font-semibold">
                  {linked ? `${run.request} · ` : 'No request · '}{run.boat || 'Robot'}
                </div>
                {linked && (
                  <div>
                    Point {i + 1} of {run.nodes.length}{isStart ? ' (start)' : isEnd ? ' (latest)' : ''}
                  </div>
                )}
                <div>{formatClock(node.time)}</div>
                <div>{items} item{items === 1 ? '' : 's'} detected</div>
              </div>
            </Tooltip>
          </CircleMarker>
        );
      })}
    </>
  );
}
