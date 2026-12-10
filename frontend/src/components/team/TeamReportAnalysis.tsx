import type { LibraryCard, LibraryRequirement } from "../../api/analysisLibrary";
import { tidyText } from "../../utils/tidyText";

const MARK: Record<LibraryRequirement["state"], { text: string; cls: string; label: string }> = {
  ok: { text: "✓", cls: "ok", label: "available" },
  creatable: { text: "+", cls: "build", label: "can be created" },
  missing: { text: "✗", cls: "bad", label: "not in your data" },
  blocked: { text: "✗", cls: "bad", label: "cannot be created" },
  clash: { text: "✗", cls: "bad", label: "a different calculation has this name" },
};

interface Props {
  card: LibraryCard;
  busy: boolean;
  onAdd: () => void;
}

/** One analysis inside an expanded report: its name, chart, each column / calculation with a tick or cross for THIS data, and Add. */
export default function TeamReportAnalysis({ card, busy, onAdd }: Props) {
  const blocked = card.fit.status === "blocked";
  const building = card.fit.needs_features;
  return (
    <div className={`team-analysis${blocked ? " team-analysis--blocked" : ""}`}>
      <div className="team-analysis__head">
        <h5 className="team-analysis__name">{card.name}</h5>
        {card.chart_type && <span className="team-analysis__chart">{card.chart_type.replace("_", " ")}</span>}
      </div>
      {card.description && <p className="team-analysis__text">{tidyText(card.description)}</p>}
      <ul className="team-analysis__reqs">
        {card.fit.requirements.map((r) => {
          const mark = MARK[r.state];
          return (
            <li key={`${r.kind}:${r.name}`} className={`team-req team-req--${mark.cls}`} title={r.note || mark.label}>
              <span className="team-req__mark" aria-label={mark.label}>{mark.text}</span>
              <span className="team-req__name">{r.name}</span>
              <span className="team-req__kind">{r.kind === "feature" ? "calculation" : "column"}</span>
              {r.state !== "ok" && r.note && <span className="team-req__note">{r.note}</span>}
            </li>
          );
        })}
      </ul>
      {card.fit.type_warnings.length > 0 && <p className="team-analysis__text">Check: {card.fit.type_warnings.join("; ")}</p>}
      {!blocked && building.length > 0 && <p className="team-analysis__text">Adding it also builds: {building.join(", ")}.</p>}
      <div className="team-analysis__actions">
        {card.already_added ? (
          <span className="team-analysis__added">{card.already_added_as ? `Already added as "${card.already_added_as}"` : "Already added"}</span>
        ) : (
          <button type="button" className="btn btn--secondary" disabled={blocked || busy} title={blocked ? card.fit.reason : undefined} onClick={onAdd}>
            {busy ? "Adding…" : "Add"}
          </button>
        )}
      </div>
    </div>
  );
}
