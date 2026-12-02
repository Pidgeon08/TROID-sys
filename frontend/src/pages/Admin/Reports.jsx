// Report Generation: a report of past cleanup requests, filtered by when they were submitted,
// status, barangay and cleanup type, to print or export (PDF or Excel). The dashboard's links
// (?from=&to=&barangay=) open it on their period. `side` "admin" is CENRO's, with every request;
// "barangay" is a barangay or NGO account's, with only its own requests (as on its Requests page).
import { useEffect, useMemo, useState } from "react";
import { useNavigate, useOutletContext, useSearchParams } from "react-router-dom";
import { FileDown, Printer, Search, Sheet, X } from "lucide-react";
import jsPDF from "jspdf";
import * as XLSX from "xlsx-js-style";
import api from "../../services/api";
import { logAudit } from "../../services/auditLog";
import { openReportPreview } from "../../utils/reportPreview";
import { formatTime12h, manilaDate, mapRequest } from "../../constants/requests";
import { Badge } from "../../components/ui/Badge";
import { LIVE, useLiveVersion } from "../../hooks/useLiveUpdates";

const CARD = "bg-white rounded-2xl border border-slate-100 shadow-[0_4px_20px_rgba(0,0,0,0.03)] print:shadow-none print:border-0";
const FIELD = "w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-700 outline-none focus:border-blue-400 focus:ring-2 focus:ring-blue-500/30";
const LABEL = "mb-1 block text-[11px] font-semibold uppercase tracking-wide text-slate-400";
const BUTTON = "inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-sm font-medium text-slate-600 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50";

const CLEANUP_TYPES = { troid_supported: "TROID Supported", unsupported: "Unsupported" };
const isDay = (value) => /^\d{4}-\d{2}-\d{2}$/.test(value || "");

const formatDay = (day) =>
  day ? new Date(`${day}T00:00:00`).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }) : "";
const generatedOn = () =>
  new Date().toLocaleString("en-US", { month: "short", day: "numeric", year: "numeric", hour: "2-digit", minute: "2-digit" });
const kg = (value) => (value ? `${Math.round(value * 100) / 100}` : "");

/** One request as the report shows it. */
function reportRow(req) {
  return {
    id: req.id,
    submittedDay: req.submittedAt ? manilaDate(new Date(req.submittedAt)) : "",
    requestedBy: req.requestedBy.name,
    barangay: req.location.barangay || req.requestedBy.barangay,
    cleanupType: CLEANUP_TYPES[req.cleanupType] || req.cleanupType,
    cleanupTypeKey: req.cleanupType,
    place: [req.collectionArea?.name, req.location.name].filter(Boolean).join(" · "),
    preferred: [formatDay(req.preferredDate), req.preferredTime ? formatTime12h(req.preferredTime) : ""].filter(Boolean).join(", "),
    status: req.status,
    completed: req.status === "Completed",
    bags: req.status === "Completed" ? req.bags : null,
    weightKg: req.status === "Completed" ? req.weightKg : null,
    recyclableKg: req.status === "Completed" ? req.recyclableKg : null,
    nonUsableKg: req.status === "Completed" ? req.nonUsableKg : null,
  };
}

const emptyFilters = { from: "", to: "", status: "", barangay: "", cleanupType: "", search: "" };

export default function Reports({ side = "admin" }) {
  const isBarangay = side === "barangay";
  const navigate = useNavigate();
  const { currentUser } = useOutletContext() || {};
  const [searchParams] = useSearchParams();
  const [requests, setRequests] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [previewBlocked, setPreviewBlocked] = useState(false);
  const [filters, setFilters] = useState(() => ({
    ...emptyFilters,
    from: isDay(searchParams.get("from")) ? searchParams.get("from") : "",
    to: isDay(searchParams.get("to")) ? searchParams.get("to") : "",
    barangay: isBarangay ? "" : searchParams.get("barangay") || "",
  }));
  const setFilter = (key) => (e) => setFilters((f) => ({ ...f, [key]: e.target.value }));

  // Loaded again when requests change anywhere, so the report stays current.
  const live = useLiveVersion(LIVE.requests);
  useEffect(() => {
    let cancelled = false;
    api.requests()
      .then((data) => {
        if (cancelled) return;
        let list = (Array.isArray(data) ? data : []).map(mapRequest);
        if (isBarangay) {
          // Its own requests, matched by name the same way as its Requests page.
          const own = (currentUser?.name || "").toLowerCase();
          list = list.filter((r) => own.length > 0 && (r.requestedBy.name || "").toLowerCase().includes(own));
        }
        setRequests(list.map(reportRow));
        setError("");
      })
      .catch((err) => {
        console.error("Failed to load requests:", err);
        if (!cancelled) setError("The requests couldn't be loaded. Please refresh the page.");
      })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [live, isBarangay, currentUser?.name]);

  const statuses = useMemo(() => [...new Set(requests.map((r) => r.status).filter(Boolean))].sort(), [requests]);
  const barangays = useMemo(() => [...new Set(requests.map((r) => r.barangay).filter(Boolean))].sort(), [requests]);

  const rows = useMemo(() => {
    const q = filters.search.trim().toLowerCase();
    return requests
      .filter((r) => (!filters.from || r.submittedDay >= filters.from) && (!filters.to || r.submittedDay <= filters.to))
      .filter((r) => !filters.status || r.status === filters.status)
      .filter((r) => !filters.barangay || r.barangay === filters.barangay)
      .filter((r) => !filters.cleanupType || r.cleanupTypeKey === filters.cleanupType)
      .filter((r) => !q || [r.id, r.requestedBy, r.barangay, r.place, r.status].some((v) => (v || "").toLowerCase().includes(q)))
      .sort((a, b) => b.submittedDay.localeCompare(a.submittedDay) || b.id.localeCompare(a.id, undefined, { numeric: true }));
  }, [requests, filters]);

  const byStatus = useMemo(() => {
    const counts = {};
    rows.forEach((r) => { counts[r.status] = (counts[r.status] || 0) + 1; });
    return Object.entries(counts).sort((a, b) => b[1] - a[1]);
  }, [rows]);
  const completed = rows.filter((r) => r.completed);
  const totals = {
    bags: completed.reduce((sum, r) => sum + (r.bags || 0), 0),
    weightKg: completed.reduce((sum, r) => sum + (r.weightKg || 0), 0),
  };

  const filtersActive = Object.entries(filters).some(([, v]) => v);
  const periodLabel = filters.from || filters.to
    ? `${filters.from ? formatDay(filters.from) : "the start"} – ${filters.to ? formatDay(filters.to) : "today"}`
    : "All dates";
  const scope = [
    `Submitted: ${periodLabel}`,
    filters.status && `Status: ${filters.status}`,
    filters.barangay && `Barangay: ${filters.barangay}`,
    filters.cleanupType && `Type: ${CLEANUP_TYPES[filters.cleanupType]}`,
    filters.search.trim() && `Search: "${filters.search.trim()}"`,
  ].filter(Boolean).join(" · ");
  const summaryText = `${rows.length} request${rows.length === 1 ? "" : "s"}`
    + (completed.length ? ` · ${completed.length} completed: ${totals.bags.toLocaleString()} bags, ${(Math.round(totals.weightKg * 100) / 100).toLocaleString()} kg` : "");
  const audit = (action, how) => logAudit({
    currentUser, action, module: "Report Generation",
    details: `${isBarangay ? `${currentUser?.name || "Barangay"}'s requests` : "Requests"} report ${how} (${scope}; ${summaryText})`,
  });

  const COLUMNS = ["Request ID", "Submitted", "Requested By", "Barangay", "Cleanup Type", "Collection Area / Location", "Preferred Date", "Status", "Bags", "Weight (kg)", "Recyclable (kg)", "Non-usable (kg)"];
  const cells = (r) => [r.id, formatDay(r.submittedDay), r.requestedBy, r.barangay, r.cleanupType, r.place, r.preferred, r.status,
    r.bags ?? "", r.weightKg ?? "", r.recyclableKg ?? "", r.nonUsableKg ?? ""];

  const handlePrint = () => {
    audit("Report printed", "printed");
    window.print();
  };

  const handleExportExcel = () => {
    const subtitle = `${scope}  ·  ${summaryText}  ·  Generated ${generatedOn()} by ${currentUser?.name || (isBarangay ? "Barangay" : "CENRO")}`;
    const ws = XLSX.utils.aoa_to_sheet([["CENRO TROID Bot — Requests Report"], [subtitle], [], COLUMNS, ...rows.map(cells)]);
    ws["!cols"] = [12, 14, 22, 16, 16, 30, 22, 24, 8, 12, 14, 15].map((wch) => ({ wch }));
    ws["!merges"] = [
      { s: { r: 0, c: 0 }, e: { r: 0, c: COLUMNS.length - 1 } },
      { s: { r: 1, c: 0 }, e: { r: 1, c: COLUMNS.length - 1 } },
    ];
    ws.A1.s = { font: { bold: true, sz: 14, color: { rgb: "1B4DE4" } } };
    ws.A2.s = { font: { italic: true, sz: 10, color: { rgb: "64748B" } } };
    COLUMNS.forEach((_, c) => {
      const cell = ws[XLSX.utils.encode_cell({ r: 3, c })];
      if (cell) cell.s = { font: { bold: true, color: { rgb: "FFFFFF" } }, fill: { fgColor: { rgb: "1B4DE4" } }, alignment: { horizontal: "center" } };
    });
    rows.forEach((_, i) => {
      for (let c = 0; c < COLUMNS.length; c++) {
        const cell = ws[XLSX.utils.encode_cell({ r: i + 4, c })];
        if (!cell) continue;
        cell.s = {
          fill: i % 2 === 1 ? { fgColor: { rgb: "F1F5F9" } } : undefined,
          border: { bottom: { style: "thin", color: { rgb: "E2E8F0" } } },
          alignment: c >= 8 ? { horizontal: "right" } : undefined,
        };
      }
    });
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, "Requests");
    const data = XLSX.write(wb, { bookType: "xlsx", type: "array" });
    // Shown in a new tab first; it is only saved if the user clicks Download there.
    const opened = openReportPreview({
      title: "Requests Report (Excel)",
      subtitle: `${scope} · ${summaryText}`,
      fileName: `requests-report-${manilaDate(new Date())}.xlsx`,
      blob: new Blob([data], { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }),
      sheets: [{ name: "Requests", html: XLSX.utils.sheet_to_html(ws, { header: "", footer: "" }) }],
      onDownload: () => audit("Report exported (Excel)", "exported to Excel"),
    });
    setPreviewBlocked(!opened);
  };

  const handleExportPdf = () => {
    const doc = new jsPDF({ orientation: "landscape" });
    const pageWidth = doc.internal.pageSize.getWidth();
    const pageHeight = doc.internal.pageSize.getHeight();
    const margin = 12;
    const BRAND = [27, 77, 228];
    // Column widths (mm) across the landscape page; the weights are merged into one column here.
    const cols = [
      { title: "Request ID", w: 22 }, { title: "Submitted", w: 22 }, { title: "Requested By", w: 36 }, { title: "Barangay", w: 26 },
      { title: "Type", w: 24 }, { title: "Collection Area / Location", w: 50 }, { title: "Preferred Date", w: 30 },
      { title: "Status", w: 36 }, { title: "Bags", w: 12, right: true }, { title: "Weight (kg)", w: 15, right: true },
    ];
    const pdfCells = (r) => [r.id, formatDay(r.submittedDay), r.requestedBy, r.barangay, r.cleanupType, r.place, r.preferred, r.status,
      r.bags ?? "", kg(r.weightKg)];
    let y = 0;

    const header = () => {
      doc.setFillColor(...BRAND);
      doc.rect(0, 0, pageWidth, 4, "F");
      doc.setFont("helvetica", "bold");
      doc.setFontSize(15);
      doc.setTextColor(15, 23, 42);
      doc.text("CENRO TROID Bot — Requests Report", margin, 14);
      doc.setFont("helvetica", "normal");
      doc.setFontSize(8.5);
      doc.setTextColor(100, 116, 139);
      doc.text(doc.splitTextToSize(scope, pageWidth - margin * 2 - 70), margin, 20);
      doc.text(`Generated ${generatedOn()} by ${currentUser?.name || (isBarangay ? "Barangay" : "CENRO")}`, pageWidth - margin, 14, { align: "right" });
      y = 28;
    };
    const tableHeader = () => {
      doc.setFillColor(...BRAND);
      doc.rect(margin, y, pageWidth - margin * 2, 7, "F");
      doc.setFont("helvetica", "bold");
      doc.setFontSize(7.5);
      doc.setTextColor(255, 255, 255);
      let x = margin;
      cols.forEach((c) => {
        doc.text(c.title, c.right ? x + c.w - 2 : x + 2, y + 4.7, c.right ? { align: "right" } : undefined);
        x += c.w;
      });
      y += 7;
    };

    header();
    doc.setFont("helvetica", "bold");
    doc.setFontSize(10);
    doc.setTextColor(15, 23, 42);
    doc.text(summaryText, margin, y);
    y += 5;
    tableHeader();
    doc.setFontSize(7.5);
    rows.forEach((r, i) => {
      const lines = pdfCells(r).map((value, c) => doc.splitTextToSize(String(value ?? ""), cols[c].w - 4));
      const height = Math.max(...lines.map((l) => l.length)) * 3.4 + 3;
      if (y + height > pageHeight - 14) {
        doc.addPage();
        header();
        tableHeader();
        doc.setFontSize(7.5);
      }
      if (i % 2 === 1) {
        doc.setFillColor(241, 245, 249);
        doc.rect(margin, y, pageWidth - margin * 2, height, "F");
      }
      doc.setFont("helvetica", "normal");
      doc.setTextColor(51, 65, 85);
      let x = margin;
      lines.forEach((text, c) => {
        const col = cols[c];
        doc.text(text, col.right ? x + col.w - 2 : x + 2, y + 4, col.right ? { align: "right" } : undefined);
        x += col.w;
      });
      y += height;
    });
    if (rows.length === 0) {
      doc.setFont("helvetica", "italic");
      doc.setTextColor(100, 116, 139);
      doc.text("No requests match these filters.", margin + 2, y + 6);
    }
    const pages = doc.getNumberOfPages();
    for (let p = 1; p <= pages; p++) {
      doc.setPage(p);
      doc.setFont("helvetica", "normal");
      doc.setFontSize(8);
      doc.setTextColor(148, 163, 184);
      doc.text(`Page ${p} of ${pages}`, pageWidth - margin, pageHeight - 6, { align: "right" });
    }
    const opened = openReportPreview({
      title: "Requests Report (PDF)",
      subtitle: `${scope} · ${summaryText}`,
      fileName: `requests-report-${manilaDate(new Date())}.pdf`,
      blob: doc.output("blob"),
      onDownload: () => audit("Report exported (PDF)", "exported to PDF"),
    });
    setPreviewBlocked(!opened);
  };

  if (loading) {
    return (
      <div className="flex h-[400px] items-center justify-center">
        <span className="text-sm font-medium text-slate-500">Loading requests...</span>
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-[1400px] animate-fade-in pb-12">
      <header className="mb-6 flex flex-wrap items-end justify-between gap-3 print:hidden">
        <div>
          <h1 className="text-[28px] font-bold leading-none tracking-tight text-slate-900">Report Generation</h1>
          <p className="mt-1.5 text-sm font-medium text-slate-500">
            {isBarangay
              ? "A report of your past cleanup requests. Filter them, then print or export the report."
              : "A report of past cleanup requests. Filter them, then print or export the report."}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button type="button" onClick={handlePrint} className={BUTTON}><Printer size={15} /> Print</button>
          <button type="button" onClick={handleExportPdf} className={BUTTON}><FileDown size={15} /> Export PDF</button>
          <button type="button" onClick={handleExportExcel} className={BUTTON}><Sheet size={15} /> Export Excel</button>
        </div>
      </header>

      {/* Print-only letterhead: the sidebar branding is hidden on paper, so this stands in for it */}
      <header className="mb-4 hidden border-b-2 border-[#1b4de4] pb-3 print:flex print:items-end print:justify-between">
        <div>
          <p className="text-lg font-bold text-slate-900">CENRO TROID Bot — Requests Report</p>
          <p className="text-xs text-slate-500">{scope}</p>
        </div>
        <p className="text-xs text-slate-500">Generated {generatedOn()} by {currentUser?.name || (isBarangay ? "Barangay" : "CENRO")}</p>
      </header>

      {error && <div className="mb-4 rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm font-medium text-red-700 print:hidden">{error}</div>}
      {previewBlocked && (
        <div className="mb-4 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800 print:hidden" role="alert">
          The report opens in a new tab, which the browser blocked. Allow pop-ups for this site and try again.
        </div>
      )}

      <div className={`${CARD} mb-5 p-4 print:hidden`}>
        <div className={`grid grid-cols-2 gap-3 md:grid-cols-3 ${isBarangay ? "xl:grid-cols-5" : "xl:grid-cols-6"}`}>
          <div>
            <label htmlFor="report-from" className={LABEL}>Submitted from</label>
            <input id="report-from" type="date" value={filters.from} max={filters.to || undefined} onChange={setFilter("from")} className={FIELD} />
          </div>
          <div>
            <label htmlFor="report-to" className={LABEL}>Submitted to</label>
            <input id="report-to" type="date" value={filters.to} min={filters.from || undefined} onChange={setFilter("to")} className={FIELD} />
          </div>
          <div>
            <label htmlFor="report-status" className={LABEL}>Status</label>
            <select id="report-status" value={filters.status} onChange={setFilter("status")} className={FIELD}>
              <option value="">All statuses</option>
              {statuses.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          </div>
          {!isBarangay && (
          <div>
            <label htmlFor="report-barangay" className={LABEL}>Barangay</label>
            <select id="report-barangay" value={filters.barangay} onChange={setFilter("barangay")} className={FIELD}>
              <option value="">All barangays</option>
              {barangays.map((b) => <option key={b} value={b}>{b}</option>)}
            </select>
          </div>
          )}
          <div>
            <label htmlFor="report-type" className={LABEL}>Cleanup type</label>
            <select id="report-type" value={filters.cleanupType} onChange={setFilter("cleanupType")} className={FIELD}>
              <option value="">All types</option>
              {Object.entries(CLEANUP_TYPES).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </div>
          <div>
            <label htmlFor="report-search" className={LABEL}>Search</label>
            <div className="relative">
              <Search size={15} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400" />
              <input
                id="report-search"
                type="search"
                value={filters.search}
                onChange={setFilter("search")}
                placeholder="ID, name, place…"
                className={`${FIELD} pl-8`}
              />
            </div>
          </div>
        </div>
        {filtersActive && (
          <button
            type="button"
            onClick={() => setFilters(emptyFilters)}
            className="mt-3 inline-flex items-center gap-1 text-xs font-semibold text-blue-600 hover:text-blue-700"
          >
            <X size={13} /> Clear filters
          </button>
        )}
      </div>

      <div className={`${CARD} overflow-hidden`}>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-slate-100 px-5 py-3.5 print:px-0">
          <p className="text-sm font-semibold text-slate-900">{summaryText}</p>
          <div className="flex flex-wrap gap-1.5">
            {byStatus.map(([status, count]) => (
              <span key={status} className="inline-flex items-center gap-1">
                <Badge status={status} className="!px-2 !py-0.5 text-[11px]" />
                <span className="text-xs font-semibold text-slate-500">{count}</span>
              </span>
            ))}
          </div>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-[13px]">
            <thead>
              <tr className="border-b border-slate-100 text-left text-[11px] font-semibold uppercase tracking-wide text-slate-400 [&>th]:whitespace-nowrap">
                <th className="px-3 py-3">Request</th>
                <th className="px-3 py-3">Submitted</th>
                <th className="px-3 py-3">Requested By</th>
                <th className="px-3 py-3">Barangay</th>
                <th className="px-3 py-3" title="TROID Supported or Unsupported (manual)">Type</th>
                <th className="px-3 py-3">Collection Area / Location</th>
                <th className="px-3 py-3">Preferred Date</th>
                <th className="px-3 py-3">Status</th>
                <th className="px-3 py-3 text-right">Bags</th>
                <th className="px-3 py-3 text-right">Weight (kg)</th>
              </tr>
            </thead>
            <tbody>
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={10} className="px-4 py-10 text-center text-sm text-slate-400">
                    {requests.length === 0 ? (isBarangay ? "You haven't sent any requests yet." : "No requests yet.") : "No requests match these filters."}
                  </td>
                </tr>
              ) : rows.map((r) => (
                <tr
                  key={r.id}
                  onClick={() => navigate(`/${isBarangay ? "barangay" : "admin"}/requests/${encodeURIComponent(r.id)}`)}
                  className="cursor-pointer border-b border-slate-50 last:border-0 hover:bg-slate-50 print:break-inside-avoid"
                >
                  <td className="whitespace-nowrap px-3 py-2.5 font-semibold text-slate-800">{r.id}</td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-slate-600">{formatDay(r.submittedDay)}</td>
                  <td className="min-w-[140px] px-3 py-2.5 text-slate-700">{r.requestedBy}</td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-slate-600">{r.barangay}</td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-slate-600">{r.cleanupTypeKey === "troid_supported" ? "TROID" : "Manual"}</td>
                  <td className="min-w-[200px] px-3 py-2.5 text-slate-600">{r.place || "—"}</td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-slate-600">{r.preferred || "—"}</td>
                  <td className="px-3 py-2.5"><Badge status={r.status} className="!px-2 !py-0.5 whitespace-nowrap text-[11px]" /></td>
                  <td className="px-3 py-2.5 text-right tabular-nums text-slate-700">{r.bags ?? "—"}</td>
                  <td className="px-3 py-2.5 text-right tabular-nums text-slate-700">{r.weightKg !== null ? kg(r.weightKg) || "0" : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
      <p className="mt-2 text-[11px] text-slate-400 print:hidden">
        Bags and weight are shown once a request is completed (its trash collection report is filed). Click a request to open it.
      </p>
    </div>
  );
}
