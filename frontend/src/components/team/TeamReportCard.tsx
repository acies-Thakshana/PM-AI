import { useState } from "react";
import { AuditApiError } from "../../api/audit";
import {
  downloadTeamReport, fetchTeamReportDetail, importTeamAnalysis, importTeamReport, unpublishTeamReport,
  type BulkImportResult, type LibraryCard, type ReportCard,
} from "../../api/analysisLibrary";
import TeamReportAnalysis from "./TeamReportAnalysis";
import TeamReportViewer from "./TeamReportViewer";

interface Props {
  sessionId: string;
  report: ReportCard;
  /** Changes when the session's analyses change, so an open report is read again (fit, "already added"). */
  refreshKey: number;
  onChanged: () => void;
}

const when = (iso: string) => (iso ? new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : "");

/** One shared report: name, who made it, View / Download / Use whole report, and a dropdown with its analyses. */
export default function TeamReportCard({ sessionId, report, refreshKey, onChanged }: Props) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<LibraryCard[] | null>(null);
  const [viewing, setViewing] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const fail = (err: unknown, fallback: string) => setMessage(err instanceof AuditApiError || err instanceof Error ? err.message : fallback);

  const load = () =>
    fetchTeamReportDetail(sessionId, report.owner_id, report.report_id)
      .then((d) => setItems(d.items))
      .catch((err) => fail(err, "Could not open this report."));

  // An open report is read again whenever the session's analyses change.
  const [seen, setSeen] = useState(refreshKey);
  if (seen !== refreshKey) {
    setSeen(refreshKey);
    if (open) void load();
  }

  const toggle = () => {
    setOpen(!open);
    if (!open) void load();
  };

  const add = (card: LibraryCard) => {
    setBusy(card.key);
    setMessage(null);
    importTeamAnalysis(sessionId, card.owner_id, card.key)
      .then(() => onChanged())
      .catch((err) => fail(err, "Could not add that analysis."))
      .finally(() => setBusy(null));
  };

  const useWhole = () => {
    setBusy("whole");
    setMessage(null);
    importTeamReport(sessionId, report.owner_id, report.report_id)
      .then((r: BulkImportResult) => {
        setMessage(
          `${r.added.length} added, ${r.skipped.length} skipped` +
            (r.skipped.length ? `: ${r.skipped.map((s) => `${s.name} (${s.reason})`).join("; ")}` : "")
        );
        onChanged();
      })
      .catch((err) => fail(err, "Could not add this report."))
      .finally(() => setBusy(null));
  };

  const stop = () => {
    setBusy("stop");
    unpublishTeamReport(sessionId, report.report_id).then(onChanged).catch((err) => fail(err, "Could not stop sharing.")).finally(() => setBusy(null));
  };

  return (
    <div className="team-report">
      <div className="team-report__head">
        <div>
          <h4 className="team-report__name">{report.name}</h4>
          <p className="team-report__meta">{report.is_mine ? "You" : report.owner_name} · {when(report.updated_at)} · {report.analysis_keys.length} analyses</p>
        </div>
        <button type="button" className="team-report__toggle" aria-expanded={open} aria-label={open ? "Hide analyses" : "Show analyses"} onClick={toggle}>
          {open ? "▴" : "▾"}
        </button>
      </div>
      <div className="team-report__buttons">
        <button type="button" className="btn btn--secondary" disabled={!report.has_snapshot} onClick={() => setViewing(true)}>View</button>
        <button type="button" className="btn btn--secondary" disabled={!report.has_file} onClick={() => downloadTeamReport(sessionId, report).catch((e) => fail(e, "Could not download."))}>Download</button>
        <button type="button" className="btn btn--primary" disabled={busy !== null || report.analysis_keys.length === 0} onClick={useWhole}>
          {busy === "whole" ? "Adding…" : "Use whole report"}
        </button>
        {report.is_mine && <button type="button" className="team-report__link" disabled={busy !== null} onClick={stop}>Stop sharing</button>}
      </div>
      {message && <p className="team-report__message">{message}</p>}
      {open && (
        <div className="team-report__items">
          {items === null ? <p className="team-report__meta">Loading…</p> : items.length === 0 ? <p className="team-report__meta">No analyses of this report are shared.</p> : (
            items.map((card) => <TeamReportAnalysis key={card.key} card={card} busy={busy === card.key} onAdd={() => add(card)} />)
          )}
        </div>
      )}
      {viewing && <TeamReportViewer sessionId={sessionId} report={report} onClose={() => setViewing(false)} />}
    </div>
  );
}
