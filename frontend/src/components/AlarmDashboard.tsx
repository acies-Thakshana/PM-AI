import Plotly from "plotly.js-dist-min";
import createPlotlyComponent from "react-plotly.js/factory";
import { useEffect, useState } from "react";
import Modal from "./Modal";
import TripInspectModal from "./TripInspectModal";
import { fetchAlarmDashboard } from "../api/audit";
import type { AlarmDashboard as AlarmDashboardData, AlarmDashboardPanel } from "../api/audit";
import { CHART_COLORS } from "../utils/chartTheme";
import { IconChevronRight } from "./icons";
import "./AlarmDashboard.css";

const Plot = createPlotlyComponent(Plotly);
const CONFIG: Partial<Plotly.Config> = { displayModeBar: false, responsive: true };

const noop = () => {};

// One analysis card per panel of the team's alarm dashboard, in the order of that dashboard.
const ORDER = ["alarmed_trips", "by_destination", "map", "by_portion", "ack_status", "ack_time", "ack_by_user", "trip_details"];
const DESCRIPTIONS: Record<string, string> = {
  alarmed_trips: "Share of the trips that had at least one alarm, for each month and year.",
  by_destination: "How many alarms each destination had, split by severity.",
  map: "Where each alarm was triggered, on a map, coloured by severity.",
  by_portion: "How far into the trip the alarms happened (in steps of 10% of the trip), split by severity.",
  ack_status: "For each destination, how many alarms were acknowledged and how many were not.",
  ack_time: "How many days it took to acknowledge the alarms, split by severity.",
  ack_by_user: "How many alarms each user acknowledged.",
  trip_details: "Every trip that had alarms: where it went, how many alarms by severity. Open Inspect to see its route and sensor readings.",
};

function Chart({ panel, height }: { panel: AlarmDashboardPanel; height: number }) {
  if (!panel.figure) return null;
  const isMap = panel.id === "map";
  const layout = {
    ...panel.figure.layout,
    height,
    font: { family: "inherit", size: 11, color: CHART_COLORS.text },
    ...(isMap
      ? {}
      : {
          xaxis: { gridcolor: CHART_COLORS.grid, automargin: true, ...(panel.figure.layout.xaxis as object | undefined) },
          yaxis: { gridcolor: CHART_COLORS.grid, automargin: true, ...(panel.figure.layout.yaxis as object | undefined) },
        }),
  } as unknown as Partial<Plotly.Layout>;
  return (
    <Plot
      data={panel.figure.data as Plotly.Data[]} layout={layout}
      config={CONFIG}
      useResizeHandler
      style={{ width: "100%" }}
      // A map drawn before its box has its final size can stay blank: measure it again once it is in place.
      onInitialized={isMap ? (_, gd) => { window.setTimeout(() => Plotly.Plots.resize(gd), 300); } : undefined}
    />
  );
}

function PanelBody({ panel, onInspect }: { panel: AlarmDashboardPanel; onInspect: (tripId: string) => void }) {
  if (panel.table) {
    const inspect = panel.inspect;
    return (
      <div className="alarm-dash__table-wrap">
        <table className="alarm-dash__table">
          <thead>
            <tr>
              {inspect && <th>Inspect</th>}
              {panel.table.columns.map((c) => <th key={c}>{c}</th>)}
            </tr>
          </thead>
          <tbody>
            {panel.table.rows.map((row, i) => (
              <tr key={i} className={row[0] === "Total" ? "alarm-dash__total" : undefined}>
                {inspect && (
                  <td>
                    <button type="button" className="btn btn--secondary btn--sm" disabled={!inspect[i]} onClick={() => onInspect(inspect[i])}>
                      Inspect
                    </button>
                  </td>
                )}
                {row.map((cell, j) => <td key={j}>{cell}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }
  // As tall as the window allows (the title and description take the rest), never cramped.
  const room = Math.round(window.innerHeight * (panel.id === "map" ? 0.72 : 0.64));
  return <Chart panel={panel} height={Math.max(260, room)} />;
}

/** The alarm analyses of the session as cards, like the other analyses: alarmed trips by month and year, alarms by destination and severity,
 * where they were triggered, where in the trip, acknowledgement status and time, who acknowledged, and a trip table with Inspect.
 * Shown only when an alarm file was added with the shipments. */
export default function AlarmDashboard({ sessionId }: { sessionId: string }) {
  const [data, setData] = useState<AlarmDashboardData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [inspect, setInspect] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    setData(null);
    setError(null);
    setOpen(null);
    fetchAlarmDashboard(sessionId)
      .then((d) => live && setData(d))
      .catch((err) => live && setError(err instanceof Error ? err.message : "Could not load the alarm analyses."));
    return () => {
      live = false;
    };
  }, [sessionId]);

  if (error) return <p className="alarm-dash__note">{error}</p>;
  if (!data?.available) return null;
  const panels = ORDER.map((id) => data.panels.find((p) => p.id === id)).filter((p): p is AlarmDashboardPanel => Boolean(p));
  const opened = panels.find((p) => p.id === open);

  return (
    <section className="alarm-dash" aria-label="Alarm analyses">
      <h3 className="alarm-dash__title">Alarm analyses</h3>
      <p className="alarm-dash__lede">
        {data.alarms?.toLocaleString()} alarms on {data.trips?.toLocaleString()} trips, from {data.source_file}. Open a card to see it in full.
      </p>
      <div className="analysis-page__grid">
        {panels.map((panel) => (
          <div
            key={panel.id}
            className="analysis-card"
            role="button"
            tabIndex={0}
            onClick={() => setOpen(panel.id)}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") setOpen(panel.id);
            }}
          >
            <div className="analysis-card__head">
              <span className="tag tag--purple">Alarm data</span>
              <span className="analysis-card__head-right">
                <span className="tag tag--success">Ready</span>
              </span>
            </div>
            <h3 className="analysis-card__name">{panel.title}</h3>
            <p className="analysis-card__description">{DESCRIPTIONS[panel.id]}</p>
            <span className="analysis-card__arrow" aria-hidden="true">
              <IconChevronRight />
            </span>
          </div>
        ))}
      </div>
      {data.missing.length > 0 && (
        <ul className="alarm-dash__missing">
          {data.missing.map((m) => <li key={m}>{m}</li>)}
        </ul>
      )}
      {opened && (
        <Modal title={opened.title} onClose={() => setOpen(null)} panelClassName="alarm-dash__modal">
          <p className="alarm-dash__lede">{DESCRIPTIONS[opened.id]}</p>
          <PanelBody panel={opened} onInspect={setInspect} />
        </Modal>
      )}
      {inspect && (
        <TripInspectModal
          sessionId={sessionId}
          tripNumber={inspect}
          programId=""
          dataVersion={0}
          onClose={() => setInspect(null)}
          onTimesSaved={noop}
          onDisabled={() => setInspect(null)}
        />
      )}
    </section>
  );
}
