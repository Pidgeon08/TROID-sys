// Resending a request that has waited 20 days without a decision. The date first asked for has
// likely passed or come too close by then, so the requester chooses the preferred date and time
// again (at least a week ahead, as on the request form); the server checks the same.
import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { Bot, Calendar, Clock, Send, X } from "lucide-react";
import api from "../services/api";
import { MIN_NOTICE_DAYS, REQUEST_TIME_SLOTS, formatTime12h, manilaDate } from "../constants/requests";
import { availabilityByDay, freeBots } from "../utils/botAvailability";

const FIELD = "w-full rounded-lg border border-slate-200 bg-white py-2.5 pl-9 pr-3 text-sm text-slate-700 outline-none focus:border-blue-400 focus:ring-2 focus:ring-blue-500/30";
const LABEL = "mb-1.5 block text-xs font-semibold text-slate-500";

const formatDay = (day) =>
  day ? new Date(`${day}T00:00:00`).toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" }) : "";

/** `waitingOn` is who it waits on ("City Admin" or "CENRO"); `onResent(raw)` gets the updated request. */
export default function ResendRequestModal({ request, waitingOn, onClose, onResent }) {
  const earliest = useMemo(() => {
    const d = new Date(`${manilaDate(new Date())}T00:00:00`);
    d.setDate(d.getDate() + MIN_NOTICE_DAYS);
    return manilaDate(d);
  }, []);
  const [date, setDate] = useState("");
  const [time, setTime] = useState(REQUEST_TIME_SLOTS.includes(request.preferredTime) ? request.preferredTime : "");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");

  // How many robots are free on the day chosen, from the cleanups already booked.
  const [fleet, setFleet] = useState(null);
  useEffect(() => {
    let cancelled = false;
    Promise.all([api.boats(), api.deploymentSchedules()])
      .then(([boats, schedules]) => {
        if (cancelled) return;
        const bots = (boats || []).filter((b) => !b.archived).map((b) => ({ id: b.id }));
        setFleet({ size: bots.length, days: availabilityByDay(bots, Array.isArray(schedules) ? schedules : []) });
      })
      .catch((err) => console.error("Failed to load the bot timetable:", err));
    return () => { cancelled = true; };
  }, []);
  const free = fleet && date ? freeBots(fleet.days[date], fleet.size) : null;

  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape" && !sending) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, sending]);

  const tooSoon = Boolean(date) && date < earliest;
  const canSend = Boolean(date && time && !tooSoon && !sending);

  const send = async (e) => {
    e.preventDefault();
    if (!canSend) return;
    setSending(true);
    setError("");
    try {
      const res = await api.resendRequest(request.id, { preferred_date: date, preferred_time: time });
      onResent(res, { date, time });
    } catch (err) {
      console.error("Failed to resend request:", err);
      setError((err.message || "").replace(/^\w+: /, "") || "Failed to resend the request. Please try again.");
      setSending(false);
    }
  };

  return createPortal(
    <div className="fixed inset-0 z-[100] flex items-center justify-center bg-slate-900/60 p-4">
      <form
        onSubmit={send}
        role="dialog"
        aria-modal="true"
        aria-labelledby="resend-title"
        className="w-full max-w-md overflow-hidden rounded-2xl border border-slate-100 bg-white shadow-2xl"
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-100 p-5">
          <div>
            <h3 id="resend-title" className="text-lg font-bold text-slate-900">Resend {request.id}</h3>
            <p className="mt-1 text-xs text-slate-500">
              The {waitingOn} will be reminded that it&apos;s still waiting for their decision. Choose the date you&apos;d now like the
              cleanup on.
            </p>
          </div>
          <button type="button" onClick={onClose} disabled={sending} className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-600" aria-label="Close">
            <X size={18} />
          </button>
        </div>

        <div className="space-y-4 p-5">
          {request.preferredDate && (
            <p className="rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-500">
              First asked for: <span className="font-semibold text-slate-700">
                {formatDay(request.preferredDate)}{request.preferredTime ? `, ${formatTime12h(request.preferredTime)}` : ""}
              </span>
            </p>
          )}
          <div>
            <label htmlFor="resend-date" className={LABEL}>New preferred date</label>
            <div className="relative">
              <Calendar size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
              <input id="resend-date" type="date" required min={earliest} value={date} onChange={(e) => setDate(e.target.value)} className={FIELD} />
            </div>
            <p className={`mt-1.5 text-[11px] ${tooSoon ? "font-medium text-red-600" : "text-slate-400"}`}>
              At least {MIN_NOTICE_DAYS} days from today: {formatDay(earliest)} or later.
            </p>
            {free !== null && !tooSoon && (
              <p className={`mt-1 flex items-center gap-1.5 text-[11px] font-medium ${free === 0 ? "text-amber-600" : "text-slate-500"}`}>
                <Bot size={13} />
                {free === 0
                  ? "No robot is free that day, so CENRO may have to move the cleanup."
                  : `${free} of ${fleet.size} robot${fleet.size === 1 ? "" : "s"} free that day.`}
              </p>
            )}
          </div>
          <div>
            <label htmlFor="resend-time" className={LABEL}>New preferred time</label>
            <div className="relative">
              <Clock size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
              <select id="resend-time" required value={time} onChange={(e) => setTime(e.target.value)} className={`${FIELD} appearance-none`}>
                <option value="">Select a preferred time</option>
                {REQUEST_TIME_SLOTS.map((slot) => <option key={slot} value={slot}>{formatTime12h(slot)}</option>)}
              </select>
            </div>
          </div>
          {error && <p role="alert" className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs font-medium text-red-700">{error}</p>}
        </div>

        <div className="flex gap-2 border-t border-slate-100 p-5">
          <button
            type="button"
            onClick={onClose}
            disabled={sending}
            className="flex-1 rounded-lg border border-slate-200 px-4 py-2.5 text-sm font-medium text-slate-600 hover:bg-slate-50 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={!canSend}
            className="flex flex-1 items-center justify-center gap-2 rounded-lg bg-[#1b4de4] px-4 py-2.5 text-sm font-semibold text-white hover:bg-[#153eb8] disabled:cursor-not-allowed disabled:opacity-50"
          >
            <Send size={15} />
            {sending ? "Resending..." : "Resend Request"}
          </button>
        </div>
      </form>
    </div>,
    document.body
  );
}
