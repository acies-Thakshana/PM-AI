import { useEffect, useState } from "react";
import { AuditApiError } from "../../api/audit";
import { fetchTeamReports, type ReportList } from "../../api/analysisLibrary";
import AirSelect from "../AirSelect";
import TeamReportCard from "./TeamReportCard";
import "./TeamSidebar.css";

interface Props {
  sessionId: string;
  /** Changes whenever the session's analyses change, so fit and "already added" are read again. */
  refreshKey: number;
  /** Called after something was added to the session. */
  onChanged: () => void;
}

const WIDE = typeof window !== "undefined" && window.matchMedia("(min-width: 1280px)").matches;

/** Left sidebar of the Analysis page: the reports colleagues on this program shared, with a person filter. */
export default function TeamSidebar({ sessionId, refreshKey, onChanged }: Props) {
  const [open, setOpen] = useState(WIDE);
  const [list, setList] = useState<ReportList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [person, setPerson] = useState("");
  const [scenario, setScenario] = useState("");

  const load = () =>
    fetchTeamReports(sessionId, person)
      .then((l) => {
        setList(l);
        setError(null);
      })
      .catch((err) => setError(err instanceof AuditApiError ? err.message : "Could not load the team's reports."));

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, person, refreshKey]);

  const off = !!list && !list.enabled;
  useEffect(() => {
    document.body.classList.toggle("team-sidebar-open", open && !off);
    return () => document.body.classList.remove("team-sidebar-open");
  }, [open, off]);

  // Feature switched off: nothing to show, the page is as it was.
  if (off) return null;

  const hasProgram = !!list?.program_id;
  const people = [{ value: "", label: "Everyone" }, ...(list?.people ?? []).map((p) => ({ value: p.user_id, label: p.is_me ? `${p.user_name} (you)` : p.user_name }))];

  return (
    <>
      <button type="button" className="team-sidebar__tab" aria-expanded={open} onClick={() => setOpen(!open)}>
        Team reports{list && list.reports.length > 0 ? ` (${list.reports.length})` : ""}
      </button>
      {open && (
        <aside className="team-sidebar" aria-label="Reports shared by your team">
          <div className="team-sidebar__head">
            <h3 className="team-sidebar__title">From your team</h3>
            <button type="button" className="team-sidebar__close" aria-label="Close" onClick={() => setOpen(false)}>×</button>
          </div>
          <p className="team-sidebar__hint">
            {hasProgram
              ? "Reports colleagues on this program downloaded. Open one to see its analyses and add the ones you want."
              : "This data has no program ID, so there are no team reports to show."}
          </p>
          <div className="team-sidebar__filters">
            <label className="team-sidebar__label">User</label>
            <AirSelect size="sm" options={people} value={person} onChange={setPerson} ariaLabel="Filter by user" />
            <label className="team-sidebar__label">Scenario</label>
            <AirSelect size="sm" options={[{ value: "", label: "All scenarios (coming soon)" }]} value={scenario} onChange={setScenario} ariaLabel="Filter by scenario" className="team-sidebar__disabled" />
          </div>
          {error && <p className="analysis-page__error">{error}</p>}
          {hasProgram && list && list.reports.length === 0 && (
            <p className="team-sidebar__hint">Nothing has been shared yet. Reports appear here once someone downloads one.</p>
          )}
          {list?.reports.map((r) => (
            <TeamReportCard key={`${r.owner_id}/${r.report_id}`} sessionId={sessionId} report={r} refreshKey={refreshKey} onChanged={() => { onChanged(); void load(); }} />
          ))}
        </aside>
      )}
    </>
  );
}
