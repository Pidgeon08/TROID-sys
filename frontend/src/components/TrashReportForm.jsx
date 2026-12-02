// The trash report filed to finish a cleanup. CENRO (Mark Session Completed) and barangays (Mark as
// Finished) use the same form. Its items follow the International Coastal Cleanup data card, grouped
// under the TROID classes; each class's count (the sum of its items) is shown beside what the robot
// counted for it on a TROID-supported cleanup, so it shows how accurate the robot's read was.
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { Bot, Check, Plus, X } from "lucide-react";
import api from "../services/api";
import { ANIMAL_CONDITIONS, SITE_TYPES, TRASH_GROUPS, TRASH_ITEMS, readAccuracy, siteTypeForWater } from "../constants/trashReport";

const INPUT = "w-full rounded-lg border border-slate-200 px-3 py-2 text-sm outline-none focus:border-emerald-400 focus:ring-2 focus:ring-emerald-500/20";
const LABEL = "mb-1.5 block text-xs font-semibold text-slate-500";

const blankItems = () => Object.fromEntries(TRASH_ITEMS.map((item) => [item, ""]));
const stripLeadingZero = (raw) => raw.replace(/^0+(?=\d)/, "");
const blankAnimal = () => ({ animal: "", condition: "alive", entangled_in: "" });

function Section({ title, hint, children }) {
  return (
    <section className="space-y-3">
      <div>
        <h4 className="text-sm font-semibold text-slate-800">{title}</h4>
        {hint && <p className="mt-0.5 text-xs text-slate-500">{hint}</p>}
      </div>
      {children}
    </section>
  );
}

function NumberField({ label, value, onChange, required = false, step = "1", min = "0", placeholder }) {
  return (
    <div>
      <label className={LABEL}>{label}</label>
      <input
        type="number"
        min={min}
        step={step}
        required={required}
        value={value}
        placeholder={placeholder}
        onChange={(e) => onChange(stripLeadingZero(e.target.value))}
        className={INPUT}
      />
    </div>
  );
}

/**
 * `onFiled(report, response)` runs once the report is saved, with what was sent; the page
 * updates itself and writes its audit entry. `onClose` closes it without saving.
 */
export default function TrashReportForm({ request, onClose, onFiled }) {
  const [siteType, setSiteType] = useState(() => siteTypeForWater(request.collectionArea?.waterBodyType));
  const [people, setPeople] = useState("");
  const [hours, setHours] = useState("");
  const [distance, setDistance] = useState("");
  const [items, setItems] = useState(blankItems);
  const [bags, setBags] = useState("");
  const [weight, setWeight] = useState("");
  const [recyclable, setRecyclable] = useState("");
  const [nonUsable, setNonUsable] = useState("");
  // Which part of the weight was typed last; the other is worked out from the total.
  const [typedPart, setTypedPart] = useState(null);
  const [animals, setAnimals] = useState([]);
  const [peculiar, setPeculiar] = useState("");
  const [notes, setNotes] = useState("");
  const [troidCount, setTroidCount] = useState(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  // What the robot counted per TROID class, for a TROID-supported cleanup.
  useEffect(() => {
    let cancelled = false;
    api.troidCount(request.id)
      .then((res) => { if (!cancelled && res.troid_assisted) setTroidCount(res.categories || {}); })
      .catch((err) => console.error("Failed to load TROID counts:", err));
    return () => { cancelled = true; };
  }, [request.id]);

  const classCount = (group) => group.items.reduce((sum, item) => sum + (Number(items[item]) || 0), 0);
  const totalItems = Object.values(items).reduce((sum, v) => sum + (Number(v) || 0), 0);
  const troidTotal = troidCount ? Object.values(troidCount).reduce((sum, n) => sum + n, 0) : null;
  // The total is recyclable + non-usable: typing one part fills in the other (total − part), and
  // changing the total updates the part that wasn't typed. Nothing is filled in while the total
  // is blank or the typed part is more than it.
  const remainder = (total, part) => {
    if (total === "" || part === "") return null;
    const rest = Math.round((Number(total) - Number(part)) * 100) / 100;
    return rest >= 0 ? String(rest) : null;
  };
  const fillOtherPart = (total, part, typed) => {
    const rest = remainder(total, part);
    if (rest === null) return;
    if (typed === "recyclable") setNonUsable(rest);
    else setRecyclable(rest);
  };
  const changeWeight = (value) => {
    setWeight(value);
    if (typedPart === "recyclable") fillOtherPart(value, recyclable, "recyclable");
    else if (typedPart === "nonUsable") fillOtherPart(value, nonUsable, "nonUsable");
  };
  const changeRecyclable = (value) => {
    setRecyclable(value);
    setTypedPart("recyclable");
    fillOtherPart(weight, value, "recyclable");
  };
  const changeNonUsable = (value) => {
    setNonUsable(value);
    setTypedPart("nonUsable");
    fillOtherPart(weight, value, "nonUsable");
  };
  const partsTooBig = weight !== "" && (Number(recyclable) > Number(weight) || Number(nonUsable) > Number(weight));
  const partsDontAddUp = weight !== "" && recyclable !== "" && nonUsable !== ""
    && Math.abs(Number(recyclable) + Number(nonUsable) - Number(weight)) > 0.01;

  const updateAnimal = (index, field, value) =>
    setAnimals((prev) => prev.map((a, i) => (i === index ? { ...a, [field]: value } : a)));

  const submit = async (e) => {
    e.preventDefault();
    if (partsTooBig || partsDontAddUp) {
      setError("Recyclable and non-usable must add up to the total weight.");
      return;
    }
    const report = {
      site_type: siteType,
      people_count: Number(people),
      hours_spent: Number(hours),
      distance_km: distance === "" ? null : Number(distance),
      trash_items: Object.fromEntries(TRASH_ITEMS.map((item) => [item, Number(items[item]) || 0])),
      bags: Number(bags),
      weight_kg: Number(weight),
      recyclable_kg: Number(recyclable),
      non_usable_kg: Number(nonUsable),
      entangled_animals: animals
        .map((a) => ({ animal: a.animal.trim(), condition: a.condition, entangled_in: a.entangled_in.trim() }))
        .filter((a) => a.animal),
      peculiar_item: peculiar.trim(),
      notes: notes.trim(),
    };
    setSubmitting(true);
    setError("");
    try {
      const res = await api.submitTrashReport(request.id, report);
      onFiled(report, res);
    } catch (err) {
      console.error("Failed to submit trash report:", err);
      setError(err.message || "The report couldn't be filed. Please try again.");
      setSubmitting(false);
    }
  };

  return createPortal(
    <div className="fixed inset-0 z-[100] flex items-center justify-center bg-slate-900/60 p-4">
      <form
        onSubmit={submit}
        className="flex max-h-[92vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-slate-100 bg-white shadow-2xl"
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-100 p-6">
          <div>
            <h3 className="text-lg font-bold text-slate-900">Trash Collection Report</h3>
            <p className="mt-1 text-xs text-slate-500">
              {request.id} · Based on the International Coastal Cleanup data card
            </p>
          </div>
          <button type="button" onClick={onClose} disabled={submitting} className="text-slate-400 hover:text-slate-600" aria-label="Close">
            <X size={18} />
          </button>
        </div>

        <div className="space-y-6 overflow-y-auto px-6 py-5">
          <Section title="Cleanup site">
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="sm:col-span-2">
                <label className={LABEL}>Type of waterway</label>
                <select required value={siteType} onChange={(e) => setSiteType(e.target.value)} className={`${INPUT} bg-white`}>
                  <option value="" disabled>Choose the type of waterway</option>
                  {SITE_TYPES.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}
                </select>
              </div>
              <NumberField label="People who worked on it" value={people} onChange={setPeople} required min="1" />
              <NumberField label="Time spent (hours)" value={hours} onChange={setHours} required step="0.25" placeholder="e.g. 2.5" />
              <NumberField label="Distance cleaned (km, optional)" value={distance} onChange={setDistance} step="0.1" />
            </div>
          </Section>

          <Section
            title="Items collected"
            hint="Count every piece found, under the TROID class it belongs to. Leave an item blank, or 0, if none were found."
          >
            {troidCount && (
              <p className="flex items-start gap-2 rounded-lg border border-sky-100 bg-sky-50 px-3 py-2 text-xs text-sky-800">
                <Bot size={14} className="mt-0.5 shrink-0" />
                Each class shows what TROID counted beside your count, so you can see how accurate its read was.
              </p>
            )}
            <div className="space-y-3">
              {TRASH_GROUPS.map((group) => {
                const yours = classCount(group);
                const counted = troidCount ? troidCount[group.cls] || 0 : null;
                const accuracy = readAccuracy(yours, counted);
                return (
                  <fieldset key={group.cls} className="rounded-xl border border-slate-200">
                    <legend className="sr-only">{group.cls}</legend>
                    <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-slate-100 bg-slate-50/70 px-3 py-2">
                      <p className="text-sm font-semibold text-slate-800">{group.cls}</p>
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                        <span className="text-slate-500">Your count <span className="font-semibold tabular-nums text-slate-800">{yours.toLocaleString()}</span></span>
                        {counted !== null && (
                          <span className="text-slate-500">TROID counted <span className="font-semibold tabular-nums text-sky-700">{counted.toLocaleString()}</span></span>
                        )}
                        {accuracy && (
                          <span className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                            accuracy.tone === "match" ? "bg-emerald-50 text-emerald-700" : "bg-amber-50 text-amber-700"
                          }`}>
                            {accuracy.tone === "match" && <Check size={12} />}
                            {accuracy.text}
                          </span>
                        )}
                      </div>
                    </div>
                    <div className="grid grid-cols-1 gap-x-4 gap-y-2.5 p-3 sm:grid-cols-2">
                      {group.items.map((item) => (
                        <div key={item}>
                          <label className="mb-1 block text-[11px] font-medium text-slate-600">{item}</label>
                          <input
                            type="number"
                            min="0"
                            value={items[item]}
                            placeholder="0"
                            onChange={(e) => setItems((prev) => ({ ...prev, [item]: stripLeadingZero(e.target.value) }))}
                            className={INPUT}
                            aria-label={item}
                          />
                        </div>
                      ))}
                    </div>
                  </fieldset>
                );
              })}
            </div>
            <p className="text-right text-xs text-slate-500">
              Total: <span className="font-semibold text-slate-700">{totalItems.toLocaleString()} pieces</span>
              {troidTotal !== null && <> · TROID counted <span className="font-semibold text-sky-700">{troidTotal.toLocaleString()}</span></>}
            </p>
          </Section>

          <Section title="Totals">
            <div className="grid grid-cols-2 gap-3">
              <NumberField label="Bags filled" value={bags} onChange={setBags} required />
              <NumberField label="Total weight (kg)" value={weight} onChange={changeWeight} required step="0.01" />
              <NumberField label="Recyclable (kg)" value={recyclable} onChange={changeRecyclable} required step="0.01" />
              <NumberField label="Non-usable (kg)" value={nonUsable} onChange={changeNonUsable} required step="0.01" />
            </div>
            {partsTooBig ? (
              <p role="alert" className="text-xs font-medium text-red-600">
                Recyclable and non-usable can&apos;t be more than the total weight ({weight} kg).
              </p>
            ) : partsDontAddUp ? (
              <p role="alert" className="text-xs font-medium text-red-600">
                Recyclable and non-usable must add up to the total weight ({weight} kg).
              </p>
            ) : (
              <p className="text-xs text-slate-500">
                Enter the total, then either recyclable or non-usable: the other is worked out for you.
              </p>
            )}
          </Section>

          <Section
            title="Entangled animals (optional)"
            hint="Any animal found caught in trash, whether it was alive or dead, and what it was caught in."
          >
            {animals.map((a, index) => (
              <div key={index} className="grid grid-cols-[1fr_auto] items-end gap-2 rounded-lg border border-slate-100 bg-slate-50/60 p-3 sm:grid-cols-[1.2fr_0.8fr_1.2fr_auto]">
                <div className="col-span-2 sm:col-span-1">
                  <label className={LABEL}>Animal</label>
                  <input required value={a.animal} maxLength={100} placeholder="e.g. Fish, bird, frog" onChange={(e) => updateAnimal(index, "animal", e.target.value)} className={`${INPUT} bg-white`} />
                </div>
                <div>
                  <label className={LABEL}>Found</label>
                  <select value={a.condition} onChange={(e) => updateAnimal(index, "condition", e.target.value)} className={`${INPUT} bg-white`}>
                    {ANIMAL_CONDITIONS.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
                  </select>
                </div>
                <div className="col-span-2 sm:col-span-1">
                  <label className={LABEL}>Caught in</label>
                  <input value={a.entangled_in} maxLength={100} placeholder="e.g. Fishing line, net, rope" onChange={(e) => updateAnimal(index, "entangled_in", e.target.value)} className={`${INPUT} bg-white`} />
                </div>
                <button
                  type="button"
                  onClick={() => setAnimals((prev) => prev.filter((_, i) => i !== index))}
                  className="col-start-2 row-start-1 mb-1 justify-self-end rounded-md p-1.5 text-slate-400 hover:bg-white hover:text-red-600 sm:col-start-auto sm:row-start-auto"
                  aria-label="Remove this animal"
                >
                  <X size={16} />
                </button>
              </div>
            ))}
            <button
              type="button"
              onClick={() => setAnimals((prev) => [...prev, blankAnimal()])}
              className="inline-flex items-center gap-1.5 rounded-lg border border-dashed border-slate-300 px-3 py-2 text-xs font-medium text-slate-600 hover:border-slate-400 hover:bg-slate-50"
            >
              <Plus size={14} />
              Add an entangled animal
            </button>
          </Section>

          <Section title="Most peculiar item collected (optional)">
            <input value={peculiar} maxLength={200} onChange={(e) => setPeculiar(e.target.value)} placeholder="e.g. A bowling ball" className={INPUT} aria-label="Most peculiar item collected" />
          </Section>

          <Section title="Notes (optional)">
            <textarea value={notes} onChange={(e) => setNotes(e.target.value)} rows={3} placeholder="Any other observations..." className={INPUT} aria-label="Notes" />
          </Section>

          {error && (
            <p role="alert" className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">{error}</p>
          )}
        </div>

        <div className="flex gap-3 border-t border-slate-100 p-6">
          <button
            type="button"
            onClick={onClose}
            disabled={submitting}
            className="flex-1 rounded-lg border border-slate-200 px-4 py-2.5 text-sm font-medium text-slate-600 transition-colors hover:bg-slate-50 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={submitting}
            className="flex-1 rounded-lg bg-emerald-600 px-4 py-2.5 text-sm font-medium text-white transition-colors hover:bg-emerald-700 disabled:opacity-50"
          >
            {submitting ? "Submitting..." : "Submit Report"}
          </button>
        </div>
      </form>
    </div>,
    document.body,
  );
}
