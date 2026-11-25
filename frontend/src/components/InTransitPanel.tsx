import { useState } from "react";
import ApiProgress from "./ApiProgress";
import { arriveTripInSwp, fetchInTransit, fetchTripRawLive } from "../api/swp";
import type { SwpTrip, SwpTripsResponse } from "../api/swp";
import { useStoredState } from "../state/sessionStore";
import { formatDateTime, fromUtcInput, utcInputValue, utcLabel, utcMs } from "../utils/swpTrips";
import type { SwpConfigState } from "../utils/swpTrips";
import { Spinner } from "./ThinkingLoader";
import Modal from "./Modal";
import TripInspectView from "./TripInspectView";
import "./TripInspectView.css";
import { IconDownload, IconSnowflake } from "./icons";
import "../pages/UploadPage.css";
import "../pages/TripsPage.css";
import "./InTransitPanel.css";

interface InTransitPanelProps {
  config: SwpConfigState;
  onConfigChange: (config: SwpConfigState) => void;
  /** Trips moved from in-transit to arrived (trip GUID -> arrival time written to SWP, UTC). Only these join the uploaded file. */
  converted: Record<string, string>;
  onConvertedChange: (converted: Record<string, string>) => void;
  /** Trip GUID -> numeric Trip ID of the converted trips (lets the server find a trip again if it lost the list). */
  numbers: Record<string, string>;
  onNumbersChange: (numbers: Record<string, string>) => void;
  disabled?: boolean;
}

const dash = (value: string | number | null | undefined) => (value == null || value === "" ? "–" : String(value));

/** Days between the departure and the arrival (both ISO), 2 decimals; null when either is missing or the order is wrong. */
function segmentDays(departure: string | null, arrivalIso: string): number | null {
  if (!departure || !arrivalIso) return null;
  const days = (utcMs(arrivalIso) - utcMs(departure)) / 86_400_000;
  return Number.isFinite(days) && days > 0 ? Math.round(days * 100) / 100 : null;
}

/** Upload mode: the arrived trips come from the uploaded file, so SWP is asked ONLY for the trips still in transit. A trip that is
 * moved to Arrived here is the one that is added to the uploaded data (its detail is fetched when the session is created). */
export default function InTransitPanel({ config, onConfigChange, converted, onConvertedChange, numbers, onNumbersChange, disabled }: InTransitPanelProps) {
  // The list is kept for the session, so leaving the page and coming back does not fetch it again.
  const [stored, setStored] = useStoredState<SwpTripsResponse | null>("inTransit.list", null);
  const [loading, setLoading] = useState(false);
  const [progressId, setProgressId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [inspect, setInspect] = useState<SwpTrip | null>(null);
  const [arrivalDraft, setArrivalDraft] = useState<Record<string, string>>({});   // trip GUID -> datetime-local text (UTC)
  const [busy, setBusy] = useState(false);
  const [arriveProgressId, setArriveProgressId] = useState<string | null>(null);

  /** The arrival in the box: what was typed, else the arrival SWP already has for the trip, else empty. */
  const shownArrival = (t: SwpTrip) => arrivalDraft[t.trip_id] ?? utcInputValue(t.arrival);

  /** Why this arrival (ISO, UTC) cannot be used for the trip, or null when it can. */
  const arrivalProblem = (t: SwpTrip, iso: string): string | null => {
    if (!iso) return "Enter a valid arrival date and time.";
    const arrival = utcMs(iso);
    if (arrival > Date.now() + 2 * 60_000) return "The arrival cannot be in the future.";
    if (t.departure && arrival <= utcMs(t.departure)) return `The arrival must be after the departure (${utcLabel(t.departure)}).`;
    return null;
  };

  const moveToArrived = async (t: SwpTrip): Promise<boolean> => {
    const name = t.number ?? t.trip_id;
    const text = shownArrival(t);
    let arrival: string | null = null;
    if (text) {
      // the box only has minutes, so while it still shows SWP's own arrival the exact time from SWP is sent
      arrival = t.arrival && text === utcInputValue(t.arrival) ? new Date(utcMs(t.arrival)).toISOString() : fromUtcInput(text);
      const problem = arrivalProblem(t, arrival);
      if (problem) {
        setError(problem);
        return false;
      }
    }
    const when = arrival ? `with arrival ${utcLabel(arrival)}` : "using the arrival SWP already has (or now, if it has none)";
    if (!window.confirm(`Move trip ${name} to Arrived in SWP, ${when}?

This changes the real trip in SWP and cannot be undone from this app.`)) return false;
    setBusy(true);
    setError(null);
    const id = crypto.randomUUID();
    setArriveProgressId(id);
    try {
      const result = await arriveTripInSwp(config.programId, t.trip_id, arrival, id);
      if (!result.ok || !result.confirmed) {
        setError(result.error ?? `SWP still reports trip ${name} as ${result.status_after ?? "unknown"}.`);
        return false;
      }
      onConvertedChange({ ...converted, [t.trip_id]: result.arrival_utc });
      onNumbersChange({ ...numbers, [t.trip_id]: name });
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update the trip in SWP.");
      return false;
    } finally {
      setBusy(false);
      setArriveProgressId(null);
    }
  };

  /** Segment days with the arrival as shown in the row (typed, else SWP's): recalculated whenever the arrival changes. */
  const shownDays = (t: SwpTrip): number | null => {
    return t.arrival ? segmentDays(t.departure, new Date(utcMs(t.arrival)).toISOString()) ?? t.segment_days : t.segment_days;
  };

  /** Segment days in the Inspect window: follows the arrival box, so it is recalculated as the arrival changes. */
  const modalDays = (t: SwpTrip): number | null => {
    const text = shownArrival(t);
    return text ? segmentDays(t.departure, fromUtcInput(text)) ?? shownDays(t) : shownDays(t);
  };

  const programId = config.programId.trim();
  const data = stored && stored.program_id === programId ? stored : null;

  const fetchList = async () => {
    setLoading(true);
    setError(null);
    const id = crypto.randomUUID();
    setProgressId(id);
    try {
      setStored(await fetchInTransit(config.programId, id));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not fetch the in-transit trips.");
    } finally {
      setLoading(false);
      setProgressId(null);
    }
  };

  const needle = search.trim().toLowerCase();
  const trips = (data?.trips ?? []).filter(
    (t) => !needle || [t.number, t.trip_id, t.product, t.origin, t.destination, t.carrier, t.template, t.trailer_id].some((v) => String(v ?? "").toLowerCase().includes(needle))
  );
  const convertedCount = Object.keys(converted).length;
  return (
    <section className="swp-card">
      <div className="swp-card__head">
        <span className="swp-card__badge" aria-hidden="true">
          <IconSnowflake />
        </span>
        <div>
          <h2 className="swp-card__title">In-transit trips (SWP)</h2>
          <p className="swp-card__sub">
            The arrived trips come from the uploaded file, so SWP is asked only for trips still in transit. Move a trip to Arrived (optionally with an
            arrival date and time) to add it to the uploaded data; trips that stay in transit are not analysed.
          </p>
        </div>
      </div>

      <div className="swp-form">
        <div className="swp-field">
          <label className="swp-field__label" htmlFor="swp-intransit-program">
            <span className="swp-step">1</span> Program ID
          </label>
          <input
            id="swp-intransit-program"
            className="swp-field__input"
            type="text"
            inputMode="numeric"
            placeholder="e.g. 651"
            value={config.programId}
            onChange={(e) => onConfigChange({ ...config, programId: e.target.value })}
            onKeyDown={(e) => {
              if (e.key === "Enter" && config.programId.trim() && !disabled && !loading) void fetchList();
            }}
            disabled={disabled || loading}
          />
          <span className="swp-field__hint">The program whose in-transit trips you want to see.</span>
        </div>
      </div>

      <div className="swp-fetchbar">
        <p className="swp-fetchbar__hint">
          {data ? `${data.total} trip(s) in transit. ` : ""}
          {convertedCount} trip(s) moved to Arrived and added to the uploaded file when you continue.
        </p>
        <button type="button" className="swp-fetch" onClick={fetchList} disabled={disabled || loading || !programId}>
          {loading ? (
            <>
              <Spinner />
              Fetching…
            </>
          ) : (
            <>
              <IconDownload />
              {data ? "Refresh in-transit trips" : "Fetch in-transit trips"}
            </>
          )}
        </button>
      </div>
      {loading && <ApiProgress progressId={progressId} fallback="Fetching the in-transit trips from SWP (it is rate limited, so this can take a minute)…" />}
      {error && <div className="upload-page__error">{error}</div>}
      {data && data.trips.length === 0 && <p className="trip-table__note">No trips are in transit.</p>}
      {data && data.trips.length > 0 && (
        <>
          <input
            className="swp-field__input intransit__search"
            type="search"
            placeholder="Search trip, product, origin, destination, carrier…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          <div className="intransit__wrap">
            <table className="intransit__table">
              <thead>
                <tr>
                  <th className="intransit__sticky-left">Trip ID</th>
                  <th>Status</th>
                  <th>Product</th>
                  <th>Origin</th>
                  <th>Destination</th>
                  <th>Carrier</th>
                  <th>Template</th>
                  <th>Trailer</th>
                  <th>Departure</th>
                  <th>Arrival in SWP</th>
                  <th>Created</th>
                  <th>Updated</th>
                  <th>Alarmed</th>
                  <th>Mean °C</th>
                  <th>Segment days</th>
                  <th className="intransit__sticky-right">Action</th>
                </tr>
              </thead>
              <tbody>
                {trips.length === 0 && (
                  <tr>
                    <td colSpan={16} className="intransit__none">No trips match.</td>
                  </tr>
                )}
                {trips.map((t) => {
                  const name = t.number ?? t.trip_id;
                  const done = Boolean(converted[t.trip_id]);
                  return (
                    <tr key={t.trip_id}>
                      <td className="intransit__sticky-left intransit__id" title={t.trip_id}>{name}</td>
                      <td>{dash(t.status)}</td>
                      <td>{dash(t.product)}</td>
                      <td>{dash(t.origin)}</td>
                      <td>{dash(t.destination)}</td>
                      <td>{dash(t.carrier)}</td>
                      <td>{dash(t.template)}</td>
                      <td>{dash(t.trailer_id)}</td>
                      <td>{formatDateTime(t.departure)}</td>
                      <td>{formatDateTime(t.arrival)}</td>
                      <td>{formatDateTime(t.created)}</td>
                      <td>{formatDateTime(t.updated)}</td>
                      <td>{t.alarmed == null ? "–" : t.alarmed ? "Yes" : "No"}</td>
                      <td>{dash(t.mean_temp)}</td>
                      <td>{dash(shownDays(t))}</td>
                      <td className="intransit__sticky-right">
                        {done ? (
                          <span>Arrived – will be added ({utcLabel(converted[t.trip_id])})</span>
                        ) : (
                          <div className="intransit__action">
                            <button type="button" className="btn btn--secondary btn--small" onClick={() => setInspect(t)} disabled={false}>
                              Inspect
                            </button>
                          </div>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
      {inspect && (
        <Modal title={`Trip ${inspect.number ?? inspect.trip_id}`} onClose={() => setInspect(null)} panelClassName="trip-inspect-modal" resetScrollKey={inspect.trip_id}>
          <div className="trip-inspect__head">
            <p className="trip-inspect__summary">
              <span className="trip-inspect__status">{inspect.status}</span>
              <span>departs {formatDateTime(inspect.departure)}</span>
              <span>arrives {inspect.arrival ? formatDateTime(inspect.arrival) : "not yet"}</span>
              <span>segment days {dash(modalDays(inspect))}</span>
            </p>
          </div>
          {converted[inspect.trip_id] ? (
            <p className="intransit__done">Moved to Arrived ({utcLabel(converted[inspect.trip_id])}). It is added to the uploaded data when you continue.</p>
          ) : (
            <div className="intransit__arrive">
              <label className="intransit__arrive-field">
                <span>Arrival date and time (UTC)</span>
                <input
                  type="datetime-local"
                  className="swp-arrival-input"
                  value={shownArrival(inspect)}
                  max={new Date().toISOString().slice(0, 16)}
                  onChange={(e) => {
                    setArrivalDraft((d) => ({ ...d, [inspect.trip_id]: e.target.value }));
                    setError(null);
                  }}
                  disabled={disabled || busy}
                />
              </label>
              <button
                type="button"
                className="btn btn--primary intransit__arrive-btn"
                disabled={disabled || busy}
                onClick={async () => {
                  if (await moveToArrived(inspect)) setInspect(null);
                }}
              >
                {busy ? <><Spinner />Updating…</> : "Move to Arrived"}
              </button>
            </div>
          )}
          {busy && <ApiProgress progressId={arriveProgressId} fallback="Moving the trip to Arrived in SWP (it writes the arrival, waits for SWP, then reads the trip back)…" />}
          {error && <div className="upload-page__error">{error}</div>}
          <TripInspectView
            sessionId=""
            tripId={inspect.trip_id}
            programId={config.programId}
            loader={() => fetchTripRawLive(inspect.trip_id, config.programId)}
          />
        </Modal>
      )}
    </section>
  );
}
