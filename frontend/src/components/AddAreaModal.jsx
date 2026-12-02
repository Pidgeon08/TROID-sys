// Adding a collection area without leaving the cleanup request form; either way the request can
// be sent to it straight away. CENRO's areas are approved as they are saved; a barangay or NGO
// account's is unofficial (pending) until CENRO approves the request sent to it.
import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { MapContainer, Polygon, Polyline, TileLayer, Tooltip, ZoomControl, useMap } from "react-leaflet";
import "leaflet/dist/leaflet.css";
import { ChevronDown, Eraser, Layers, Pencil, Save, Undo2, X } from "lucide-react";
import api from "../services/api";
import { logAudit } from "../services/auditLog";
import { TILE_URL, TILE_ATTRIBUTION } from "../services/mapTiles";
import { AreaDraftLayers, BarangayOutline, OverlapNote, WaterNote, WaterwaysLayer } from "./AreaDrawing";
import { overlappingArea } from "../utils/areaOverlap";
import { useAreaDraft } from "../hooks/useAreaDraft";
import { BARANGAYS, areaSizeProblem, barangayBounds } from "../utils/barangayBoundaries";
import { MOSTLY_LAND_RATIO, areaWater } from "../utils/coverage";
import { EMPTY_AREA_DETAILS, WATER_BODY_TYPES, areaDetailsToApi } from "../constants/collectionAreas";
import { AREA_COLOR, serverReason, shapeSize } from "../utils/collectionAreaInfo";

const SAN_FERNANDO = [16.6195, 120.314];
const OTHER = "#64748b";
const FIELD =
  "w-full rounded-lg border border-slate-200 bg-white py-2.5 px-3 text-sm text-slate-700 placeholder:text-slate-400 outline-none focus:border-blue-400 focus:ring-2 focus:ring-blue-500/30";
const LABEL = "block text-xs font-semibold text-slate-500 mb-1.5";
const SHAPE_BUTTON =
  "flex flex-1 items-center justify-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-medium text-slate-600 hover:bg-slate-50 transition-colors disabled:opacity-40 disabled:cursor-not-allowed";

/**
 * The map is created while the dialog is still being laid out: measure it again, then show the
 * barangay, or it would be left with grey, tile-less strips.
 */
function SettleMap({ barangay }) {
  const map = useMap();
  useEffect(() => {
    const timer = setTimeout(() => {
      map.invalidateSize();
      const bounds = barangayBounds(barangay);
      if (bounds) map.fitBounds(bounds, { padding: [30, 30] });
    }, 80);
    return () => clearTimeout(timer);
    // Only once, when the dialog opens; BarangayOutline moves the map when the barangay changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [map]);
  return null;
}

/** An area that is already there, faint, so the new one can be drawn beside it. */
function ExistingArea({ area }) {
  const points = area.points || [];
  if (points.length < (area.closed === false ? 2 : 3)) return null;
  const options = { color: OTHER, weight: 2, dashArray: "5 5", fillColor: OTHER, fillOpacity: 0.06 };
  const tooltip = <Tooltip sticky>{area.name}{area.status === "pending" ? " (awaiting approval)" : ""}</Tooltip>;
  return area.closed === false
    ? <Polyline positions={points} pathOptions={options}>{tooltip}</Polyline>
    : <Polygon positions={points} pathOptions={options}>{tooltip}</Polygon>;
}

/**
 * `forCenro` says who is adding it: CENRO picks any barangay and its area is approved at once; a
 * barangay or NGO account draws in its own `barangay` and the area waits for CENRO. `areas` are
 * the areas already there (raw from the API), shown for reference. `onCreated(area)` gets the
 * saved area as the API returns it.
 */
export default function AddAreaModal({ forCenro = false, barangay = "", areas = [], currentUser, onCreated, onClose }) {
  const [form, setForm] = useState({ barangay, name: "", color: AREA_COLOR, ...EMPTY_AREA_DETAILS });
  const draft = useAreaDraft();
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");

  // Ready to draw as soon as the barangay is known.
  useEffect(() => {
    if (barangay) draft.start();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape" && !saving) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, saving]);

  const shapeWater = useMemo(
    () => (draft.canSave ? areaWater(draft.points, draft.isPolygon) : null),
    [draft.canSave, draft.points, draft.isPolygon]
  );
  const sizeProblem = useMemo(
    () => (draft.canSave && draft.isPolygon ? areaSizeProblem(draft.points, form.barangay) : null),
    [draft.canSave, draft.isPolygon, draft.points, form.barangay]
  );
  // Every area in use (official or not, in any barangay), which the new one may not overlap. Until
  // they load, the areas the form already has stand in; the server checks again on saving.
  const [allAreas, setAllAreas] = useState(null);
  useEffect(() => {
    let cancelled = false;
    api.collectionAreas()
      .then((data) => { if (!cancelled && Array.isArray(data)) setAllAreas(data); })
      .catch((err) => console.error("Failed to load the collection areas:", err));
    return () => { cancelled = true; };
  }, []);
  const existing = useMemo(() => (allAreas || areas).filter((a) => !a.archived && a.status !== "declined"), [allAreas, areas]);
  const overlapsArea = useMemo(
    () => (draft.canSave ? overlappingArea(draft.points, draft.isPolygon, existing) : null),
    [draft.canSave, draft.points, draft.isPolygon, existing]
  );
  const shapeReady = draft.canSave && shapeWater?.status !== "none" && !sizeProblem && !overlapsArea;
  const canSave = Boolean(form.barangay && form.name.trim() && shapeReady && !saving);
  // Areas near the barangay too, so the new one can be drawn beside them.
  const shownAreas = existing;

  const setField = (field) => (e) => setForm((prev) => ({ ...prev, [field]: e.target.value }));

  const chooseBarangay = (value) => {
    // A shape drawn for one barangay can't move to another, so a new barangay means drawing again.
    setForm((prev) => ({ ...prev, barangay: value }));
    draft.start();
  };

  const save = async () => {
    if (!canSave) return;
    if (shapeWater?.status === "mostlyLand" && !confirm(
      `Most of this ${draft.isPolygon ? "area" : "line"} is land: it has more than ${MOSTLY_LAND_RATIO} times as much land as waterway. `
      + "TROID only cleans the water. Save it anyway?"
    )) return;
    setSaving(true);
    setSaveError("");
    try {
      const created = await api.createCollectionArea({
        name: form.name.trim(),
        color: form.color,
        ...areaDetailsToApi(form),
        barangay: form.barangay,
        points: draft.points,
        closed: draft.isPolygon,
        submitted_by: currentUser?.name || (forCenro ? "CENRO" : "Barangay"),
      });
      logAudit({
        currentUser,
        action: forCenro ? "Collection area added" : "Collection area submitted",
        module: "Collection Areas",
        details: forCenro
          ? `${created.name} (${created.area_id}) added for ${created.barangay} from the request form`
          : `${created.name} (${created.area_id}) added as an unofficial area by ${currentUser?.name || "a barangay"} from the request form`,
      });
      onCreated(created);
      onClose();
    } catch (err) {
      console.error("Failed to save collection area:", err);
      setSaveError(serverReason(err, "The area couldn't be saved. Please try again."));
    } finally {
      setSaving(false);
    }
  };

  const hint = !form.barangay
    ? { cls: "border-amber-200 text-amber-800", text: "Choose the barangay first. The map moves to its boundary." }
    : draft.drawing
      ? {
          cls: "border-amber-200 text-amber-800",
          text: `Click the map inside ${form.barangay}'s dashed outline, or on the water just off it, to add points. Click the first (blue) point to close a filled polygon.`,
        }
      : draft.points.length > 0
        ? {
            cls: "border-blue-100 text-[#1b4de4]",
            text: "Drag a point to move it. Click a small white dot between two points to add one there; right-click a point to remove it.",
          }
        : null;

  return createPortal(
    <div className="fixed inset-0 z-[110] flex items-center justify-center bg-slate-900/60 p-4">
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Add a collection area"
        className="flex max-h-[94vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-slate-100 bg-white shadow-2xl"
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
          <div className="min-w-0">
            <h3 className="flex items-center gap-2 text-lg font-bold text-slate-900">
              <Layers size={18} className="text-slate-400" /> {forCenro ? "Add Collection Area" : "Add a New Collection Area"}
            </h3>
            <p className="mt-0.5 text-xs text-slate-500">
              {forCenro
                ? "Draw the stretch of waterway to clean. Areas CENRO adds are approved straight away and chosen for this request."
                : "Draw the stretch of waterway to clean. It's chosen for this request as an unofficial area, and becomes an official collection area when CENRO approves the request."}
            </p>
          </div>
          <button type="button" onClick={onClose} disabled={saving} className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-600" aria-label="Close">
            <X size={18} />
          </button>
        </div>

        <div className="grid min-h-0 flex-1 grid-cols-1 lg:grid-cols-[320px_minmax(0,1fr)]">
          {/* The form */}
          <div className="min-h-0 space-y-3 overflow-y-auto border-b border-slate-100 p-5 lg:border-b-0 lg:border-r">
            {forCenro ? (
              <div>
                <label htmlFor="new-area-barangay" className={LABEL}>Barangay</label>
                <div className="relative">
                  <select
                    id="new-area-barangay"
                    value={form.barangay}
                    onChange={(e) => chooseBarangay(e.target.value)}
                    className={`${FIELD} appearance-none pr-9`}
                  >
                    <option value="" disabled>Select a barangay</option>
                    {BARANGAYS.map((b) => <option key={b} value={b}>{b}</option>)}
                  </select>
                  <ChevronDown size={16} className="absolute right-3 top-1/2 -translate-y-1/2 text-slate-400 pointer-events-none" />
                </div>
              </div>
            ) : (
              <div>
                <p className={LABEL}>Barangay</p>
                <p className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2.5 text-sm text-slate-700">{form.barangay}</p>
              </div>
            )}

            <div>
              <label htmlFor="new-area-name" className={LABEL}>Area Name</label>
              <input
                id="new-area-name"
                type="text"
                value={form.name}
                onChange={setField("name")}
                maxLength={100}
                placeholder="e.g. Carlatan Creek Reach"
                className={FIELD}
              />
            </div>

            <div>
              <p className={LABEL}>Area Color</p>
              <div className="flex items-center gap-2.5 rounded-lg border border-slate-200 bg-white px-3 py-2">
                <input
                  type="color"
                  value={form.color}
                  onChange={setField("color")}
                  className="h-7 w-9 shrink-0 cursor-pointer rounded border border-slate-200 bg-transparent p-0"
                  aria-label="Area color"
                />
                <span className="text-xs font-medium uppercase text-slate-500">{form.color}</span>
              </div>
            </div>

            <div className="space-y-2 rounded-lg bg-slate-50 px-3 py-2.5 text-xs text-slate-500">
              <div className="flex items-center justify-between">
                <span>Points</span>
                <span className="font-semibold text-slate-700">
                  {draft.points.length}
                  {draft.canSave ? ` · ${shapeSize({ closed: draft.isPolygon, points: draft.points })}` : ""}
                </span>
              </div>
              {sizeProblem && (
                <p className="rounded-md border border-red-100 bg-red-50 px-2.5 py-2 text-red-700" role="alert">
                  Too large: {sizeProblem} It can&apos;t be saved until it&apos;s smaller.
                </p>
              )}
              {overlapsArea && <OverlapNote area={overlapsArea} />}
              {shapeWater && <WaterNote water={shapeWater} />}
              <div className="flex gap-2">
                <button type="button" onClick={draft.undo} disabled={!draft.canUndo} className={SHAPE_BUTTON}>
                  <Undo2 className="h-4 w-4" /> Undo
                </button>
                <button
                  type="button"
                  onClick={() => draft.start()}
                  disabled={!form.barangay || (draft.drawing && draft.points.length === 0)}
                  className={SHAPE_BUTTON}
                >
                  {draft.points.length === 0 && !draft.drawing
                    ? <><Pencil className="h-4 w-4" /> Draw</>
                    : <><Eraser className="h-4 w-4" /> Redraw</>}
                </button>
              </div>
            </div>

            <div className="border-t border-slate-100 pt-2">
              <p className="text-xs font-bold text-slate-700">
                Details <span className="font-medium text-slate-400">(optional, for the operator and workers)</span>
              </p>
            </div>

            <div>
              <label htmlFor="new-area-description" className={LABEL}>Description</label>
              <textarea
                id="new-area-description"
                value={form.description}
                onChange={setField("description")}
                rows={2}
                placeholder="What the area is and what usually collects there"
                className={FIELD}
              />
            </div>

            <div className="grid grid-cols-2 gap-2">
              <div>
                <label htmlFor="new-area-water-type" className={LABEL}>Water body</label>
                <div className="relative">
                  <select id="new-area-water-type" value={form.waterBodyType} onChange={setField("waterBodyType")} className={`${FIELD} appearance-none pr-8`}>
                    <option value="">Not set</option>
                    {WATER_BODY_TYPES.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}
                  </select>
                  <ChevronDown size={16} className="absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-400 pointer-events-none" />
                </div>
              </div>
              <div>
                <label htmlFor="new-area-water-name" className={LABEL}>Its name</label>
                <input
                  id="new-area-water-name"
                  type="text"
                  value={form.waterBodyName}
                  onChange={setField("waterBodyName")}
                  maxLength={100}
                  placeholder="e.g. Carlatan Creek"
                  className={FIELD}
                />
              </div>
            </div>

            <div>
              <label htmlFor="new-area-hazards" className={LABEL}>Hazards</label>
              <textarea
                id="new-area-hazards"
                value={form.hazards}
                onChange={setField("hazards")}
                rows={2}
                placeholder="e.g. Strong current after rain, submerged rocks near the outlet"
                className={FIELD}
              />
            </div>
          </div>

          {/* The map */}
          <div className="relative min-h-[360px] lg:min-h-[520px]">
            <MapContainer center={SAN_FERNANDO} zoom={14} zoomControl={false} style={{ height: "100%", width: "100%", position: "absolute", inset: 0 }}>
              <TileLayer url={TILE_URL} attribution={TILE_ATTRIBUTION} />
              <ZoomControl position="bottomright" />
              <SettleMap barangay={form.barangay} />
              <BarangayOutline barangay={form.barangay} />
              <WaterwaysLayer />
              {shownAreas.map((a) => <ExistingArea key={a.id} area={a} />)}
              <AreaDraftLayers draft={draft} barangay={form.barangay} color={form.color} />
            </MapContainer>

            <div className="pointer-events-none absolute left-3 top-3 z-[500] flex max-w-[calc(100%-1.5rem)] flex-col items-start gap-2 sm:max-w-sm">
              {hint && (
                <div className={`pointer-events-auto rounded-xl border bg-white/95 px-3 py-2 text-xs font-medium shadow-sm ${hint.cls}`}>{hint.text}</div>
              )}
              {draft.notice && (
                <div className="pointer-events-auto rounded-xl border border-red-100 bg-red-50 px-3 py-2 text-xs font-medium text-red-700 shadow-sm" role="alert">
                  {draft.notice}
                </div>
              )}
            </div>
            {draft.drawing && (
              <div className="absolute bottom-3 left-3 z-[500]">
                <button
                  type="button"
                  onClick={draft.stop}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white/95 px-3 py-1.5 text-xs font-medium text-slate-600 shadow-sm hover:bg-white"
                >
                  <X className="h-3.5 w-3.5" /> Stop drawing
                </button>
              </div>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-100 px-5 py-4">
          <p className="min-w-0 flex-1 text-xs">
            {saveError
              ? <span className="font-medium text-red-600" role="alert">{saveError}</span>
              : <span className="text-slate-400">
                  {!form.name.trim() ? "Give the area a name, then draw it on the map." : !draft.canSave ? "Draw at least 3 points for an area, or 2 for a line." : ""}
                </span>}
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={onClose}
              disabled={saving}
              className="rounded-lg border border-slate-200 px-4 py-2 text-sm font-medium text-slate-600 hover:bg-slate-50 disabled:opacity-50"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={save}
              disabled={!canSave}
              className="inline-flex items-center gap-1.5 rounded-lg bg-[#1b4de4] px-4 py-2 text-sm font-medium text-white hover:bg-[#153eb8] disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Save className="h-4 w-4" />
              {saving ? "Saving…" : forCenro ? "Save & Use Area" : "Use as Unofficial Area"}
            </button>
          </div>
        </div>
      </div>
    </div>,
    document.body
  );
}
