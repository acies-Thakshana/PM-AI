import { useEffect, useState } from "react";
import { AuditApiError, type AnalysisRepositoryEntry } from "../../api/audit";
import { fetchTeamAnalyses, importTeamAnalysis, unpublishTeamAnalysis, type LibraryCard, type LibraryList } from "../../api/analysisLibrary";
import { tidyText } from "../../utils/tidyText";
import { IconLayers } from "../icons";
import Modal from "../Modal";
import "./TeamAnalysesPanel.css";

interface Props {
  sessionId: string;
  /** Changes whenever the session's analyses change (added by hand, by the assistant...), so the list and the fit are read again. */
  refreshKey: number;
  /** Called with the copy that was added, after the import went through. */
  onImported: (entry: AnalysisRepositoryEntry) => void;
}

const FIT_TEXT: Record<LibraryCard["fit"]["status"], string> = {
  ok: "",
  needs_features: "Needs a calculation that is not in this report yet",
  missing_columns: "Not applicable to this data",
};

function Card({ card, busy, onAdd, onUnpublish }: { card: LibraryCard; busy: boolean; onAdd: () => void; onUnpublish: () => void }) {
  const blocked = card.fit.status === "missing_columns";
  return (
    <div className={`team-card${blocked ? " team-card--blocked" : ""}`}>
      <h4 className="team-card__name">{card.name}</h4>
      {card.description && <p className="team-card__description">{tidyText(card.description)}</p>}
      {card.also_by.length > 0 && <p className="team-card__meta">Also made by {card.also_by.join(", ")}</p>}
      {card.similar_to.length > 0 && <p className="team-card__meta">Looks similar to: {card.similar_to.join(", ")}</p>}
      {card.name_clash && !card.already_added && <p className="team-card__meta">You have an analysis with this name; it will be added as a separate copy.</p>}
      {card.fit.status !== "ok" && (
        <p className="team-card__warn">
          {FIT_TEXT[card.fit.status]}
          {card.fit.reason ? `: ${card.fit.reason}` : ""}
        </p>
      )}
      {card.fit.type_warnings.map((w) => (
        <p key={w} className="team-card__meta">{w}</p>
      ))}
      <div className="team-card__actions">
        {card.already_added ? (
          <span className="team-card__added">{card.already_added_as ? `Already in this report as "${card.already_added_as}"` : "Already in this report"}</span>
        ) : (
          <button type="button" className="btn btn--secondary" disabled={blocked || busy} onClick={onAdd}>
            {busy ? "Adding…" : "Add this analysis"}
          </button>
        )}
        {card.is_mine && (
          <button type="button" className="team-card__link" disabled={busy} onClick={onUnpublish}>
            Stop sharing
          </button>
        )}
      </div>
    </div>
  );
}

export default function TeamAnalysesPanel({ sessionId, refreshKey, onImported }: Props) {
  const [list, setList] = useState<LibraryList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const load = (text = query) =>
    fetchTeamAnalyses(sessionId, text)
      .then((result) => {
        setList(result);
        setError(null);
      })
      .catch((err) => setError(err instanceof AuditApiError ? err.message : "Could not load the team's analyses."));

  useEffect(() => {
    void load("");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, refreshKey]);

  // The feature is off (nothing to show) or the session has no program ID: no panel at all, the page is as it was.
  if (list && !list.enabled) return null;

  const add = (card: LibraryCard) => {
    setBusyKey(`${card.owner_id}/${card.key}`);
    importTeamAnalysis(sessionId, card.owner_id, card.key)
      .then((entry) => {
        onImported(entry);
        return load();
      })
      .catch((err) => setError(err instanceof AuditApiError ? err.message : "Could not add that analysis."))
      .finally(() => setBusyKey(null));
  };

  const stopSharing = (card: LibraryCard) => {
    setBusyKey(`${card.owner_id}/${card.key}`);
    unpublishTeamAnalysis(sessionId, card.key)
      .then(() => load())
      .catch((err) => setError(err instanceof AuditApiError ? err.message : "Could not stop sharing that analysis."))
      .finally(() => setBusyKey(null));
  };

  const hasProgram = !!list?.program_id;
  const people = (list?.people ?? []).filter((p) => p.items.length > 0);
  const usable = (c: LibraryCard) => c.fit.status !== "missing_columns";

  return (
    <div className="analysis-page__custom-panel">
      <div className="analysis-page__panel-head-text">
        <span className="analysis-page__panel-icon analysis-page__panel-icon--blue">
          <IconLayers />
        </span>
        <div>
          <h3 className="analysis-page__custom-panel-title">From your team on this program</h3>
          <p className="analysis-page__custom-panel-hint">
            {hasProgram
              ? "Analyses colleagues on this program shared by putting them in a report. You choose which ones to add; only the analysis is shared, never anyone's data."
              : "This data has no program ID, so there are no team analyses to show."}
          </p>
        </div>
      </div>
      {error && <p className="analysis-page__error analysis-page__panel-error">{error}</p>}
      <button
        type="button"
        className="btn btn--secondary analysis-page__panel-btn"
        disabled={!hasProgram}
        onClick={() => {
          setOpen(true);
          void load();
        }}
      >
        {list && list.applicable > 0 ? `View Team Analyses (${list.applicable})` : "View Team Analyses"}
      </button>

      {open && (
        <Modal title="From your team on this program" onClose={() => setOpen(false)}>
          <input
            className="team-search"
            type="search"
            placeholder="Search by name or description"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              void load(e.target.value);
            }}
          />
          {people.length === 0 ? (
            <p className="analysis-page__ai-panel-hint">Nothing has been shared on this program yet. Analyses appear here once someone downloads a report that contains them.</p>
          ) : (
            people.map((person) => {
              const fitting = person.items.filter(usable);
              const notApplicable = person.items.filter((c) => !usable(c));
              return (
                <section key={person.user_id} className="team-person">
                  <h3 className="team-person__name">{person.is_me ? "You" : person.user_name}</h3>
                  <div className="analysis-page__ai-grid">
                    {fitting.map((card) => (
                      <Card key={card.key} card={card} busy={busyKey === `${card.owner_id}/${card.key}`} onAdd={() => add(card)} onUnpublish={() => stopSharing(card)} />
                    ))}
                  </div>
                  {notApplicable.length > 0 && (
                    <details className="team-person__na">
                      <summary>Not applicable to this data ({notApplicable.length})</summary>
                      <div className="analysis-page__ai-grid">
                        {notApplicable.map((card) => (
                          <Card key={card.key} card={card} busy={busyKey === `${card.owner_id}/${card.key}`} onAdd={() => add(card)} onUnpublish={() => stopSharing(card)} />
                        ))}
                      </div>
                    </details>
                  )}
                </section>
              );
            })
          )}
          {list?.truncated && <p className="analysis-page__ai-panel-hint">Showing the first {list.total > 100 ? 100 : list.total}. Search to narrow it down.</p>}
        </Modal>
      )}
    </div>
  );
}
