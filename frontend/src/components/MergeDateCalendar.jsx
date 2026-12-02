// The calendar shown while merging requests: each request's preferred date is marked with its ID
// and time, the dates the merged cleanup can be on are highlighted, and the chosen one is filled.
// Only the months that hold a request's date are shown.
import { formatTime12h } from "../constants/requests";

const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const pad = (n) => String(n).padStart(2, "0");

function monthDays(year, month) {
  const first = new Date(year, month, 1).getDay();
  const count = new Date(year, month + 1, 0).getDate();
  return [...Array(first).fill(null), ...Array.from({ length: count }, (_, i) => `${year}-${pad(month + 1)}-${pad(i + 1)}`)];
}

/**
 * `entries` are [{ day, id, time, main }] (main: the request merged into), `choices` the days that
 * can be chosen, `value` the chosen one. `onChange(day)` is called when a choosable day is clicked.
 */
export default function MergeDateCalendar({ entries, choices, value, onChange }) {
  const byDay = {};
  entries.forEach((e) => { (byDay[e.day] = byDay[e.day] || []).push(e); });
  const months = [...new Set(entries.map((e) => e.day.slice(0, 7)))].sort();
  const canChoose = choices.length > 1;

  return (
    <div className="space-y-3">
      {months.map((ym) => {
        const [year, month] = ym.split("-").map(Number);
        return (
          <div key={ym}>
            <p className="mb-1.5 text-xs font-bold text-slate-700">
              {new Date(year, month - 1, 1).toLocaleDateString("en-US", { month: "long", year: "numeric" })}
            </p>
            <div className="grid grid-cols-7 gap-1 text-center text-[10px] font-semibold uppercase text-slate-400">
              {WEEKDAYS.map((d) => <span key={d}>{d}</span>)}
            </div>
            <div className="mt-1 grid grid-cols-7 gap-1">
              {monthDays(year, month - 1).map((day, i) => {
                if (!day) return <span key={`blank-${i}`} />;
                const here = byDay[day] || [];
                const choosable = choices.includes(day);
                const chosen = day === value;
                const tone = chosen
                  ? "border-indigo-600 bg-indigo-600 text-white"
                  : choosable
                    ? "border-indigo-300 bg-indigo-50 text-indigo-900 hover:border-indigo-500"
                    : here.length
                      ? "border-slate-200 bg-slate-100 text-slate-500"
                      : "border-transparent text-slate-400";
                const body = (
                  <>
                    <span className="block text-[11px] font-semibold">{Number(day.slice(8))}</span>
                    {here.map((e) => (
                      <span key={e.id} className="mt-0.5 block truncate text-[9px] font-medium leading-tight" title={`${e.id}${e.time ? ` · ${formatTime12h(e.time)}` : ""}`}>
                        {e.main ? "★ " : ""}{e.id.replace(/^REQ-/, "")}{e.time ? ` ${formatTime12h(e.time).replace(":00 ", "")}` : ""}
                      </span>
                    ))}
                  </>
                );
                const cls = `min-h-[52px] rounded-md border p-1 text-left align-top ${tone}`;
                return canChoose && choosable ? (
                  <button key={day} type="button" onClick={() => onChange(day)} aria-pressed={chosen} className={`${cls} cursor-pointer`}>
                    {body}
                  </button>
                ) : (
                  <div key={day} className={cls}>{body}</div>
                );
              })}
            </div>
          </div>
        );
      })}
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-slate-500">
        <span className="flex items-center gap-1.5"><span className="h-3 w-3 rounded border border-slate-200 bg-slate-100" /> A request&apos;s date</span>
        {canChoose && <span className="flex items-center gap-1.5"><span className="h-3 w-3 rounded border border-indigo-300 bg-indigo-50" /> Can be chosen</span>}
        <span className="flex items-center gap-1.5"><span className="h-3 w-3 rounded bg-indigo-600" /> Cleanup date</span>
        <span>★ the request merged into</span>
      </div>
    </div>
  );
}
