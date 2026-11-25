import { useEffect, useState } from "react";
import { disableTripInSwp, fetchSessionTrips } from "../api/swp";
import type { SwpSessionTrip, SwpTimesResult } from "../api/swp";
import Modal from "./Modal";
import TripInspectView from "./TripInspectView";
import TripTimesEditor from "./TripTimesEditor";
import { Spinner } from "./ThinkingLoader";
import { IconTrash } from "./icons";
import { formatDateTime } from "../utils/swpTrips";
import "./TripInspectView.css";

interface TripInspectModalProps {
  sessionId: string;
  /** The trip, by its SWP key (GUID) or by the numeric Trip ID that the outlier tables show. */
  tripKey?: string;
  tripNumber?: string;
  /** The SWP program of the loaded trips (to write times back to SWP). */
  programId: string;
  /** Bumped whenever the audited data changed, so the numbers shown here are read again. */
  dataVersion: number;
  onClose: () => void;
  onTimesSaved: (tripKey: string, result: SwpTimesResult) => void;
  /** The trip was disabled in SWP and taken out of the data: the page closes this window and reads the data again. */
  onDisabled: (tripKey: string) => void;
}

/** The Delete (disable in SWP) icon is greyed out for now: set to true to switch it on. */
const SHOW_DELETE_TRIP = false;

/** One trip in detail: its departure and arrival (editable), the route on a map and every raw sensor reading in one chart. */
export default function TripInspectModal({ sessionId, tripKey, tripNumber, programId, dataVersion, onClose, onTimesSaved, onDisabled }: TripInspectModalProps) {
  const [trip, setTrip] = useState<SwpSessionTrip | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [disabling, setDisabling] = useState(false);
  const [disableError, setDisableError] = useState<string | null>(null);

  const disable = async () => {
    if (!trip) return;
    const name = trip.trip_number ?? trip.trip_id;
    if (!window.confirm(`Delete trip ${name}?

This DISABLES the trip in SWP (it stays there but is switched off) and removes it from this data. This app cannot switch it on again.`)) return;
    setDisabling(true);
    setDisableError(null);
    try {
      const result = await disableTripInSwp(sessionId, trip.trip_id, programId);
      if (!result.ok) {
        setDisableError(result.error ?? "SWP refused to disable the trip.");
      } else if (!result.confirmed) {
        setDisableError(`SWP accepted the call but still reports the trip as ${result.status_after ?? "unknown"}, so it was not removed here. Check the trip in SWP.`);
      } else {
        onDisabled(trip.trip_id);
      }
    } catch (err) {
      setDisableError(err instanceof Error ? err.message : "Could not disable the trip in SWP.");
    } finally {
      setDisabling(false);
    }
  };

  useEffect(() => {
    let live = true;
    setError(null);
    fetchSessionTrips(sessionId)
      .then((list) => {
        if (!live) return;
        const found = list.find((t) => (tripKey ? t.trip_id === tripKey : t.trip_number === tripNumber));
        if (found) setTrip(found);
        else setError("This trip is not in the audited data any more.");
      })
      .catch((err) => live && setError(err instanceof Error ? err.message : "Could not load the trip."));
    return () => {
      live = false;
    };
  }, [sessionId, tripKey, tripNumber, dataVersion]);

  const title = `Trip ${trip?.trip_number ?? tripNumber ?? tripKey ?? ""}`;
  return (
    <Modal title={title} onClose={onClose} panelClassName="trip-inspect-modal" resetScrollKey={trip?.trip_id ?? tripKey ?? tripNumber}>
      {error && <p className="trip-inspect__error">{error}</p>}
      {!error && !trip && <p className="trip-inspect__note">Loading…</p>}
      {trip && (
        <>
          <div className="trip-inspect__head">
            <p className="trip-inspect__summary">
              <span className="trip-inspect__status">{trip.status ?? "–"}</span>
              <span>departs {formatDateTime(trip.departure)}</span>
              <span>arrives {formatDateTime(trip.arrival)}</span>
              {trip.segment_days != null && <span>{trip.segment_days} segment days</span>}
              {trip.mean_temp != null && <span>mean {trip.mean_temp} °C</span>}
            </p>
            <button
              type="button"
              className="trip-inspect__delete-btn"
              onClick={() => void disable()}
              disabled={disabling || !SHOW_DELETE_TRIP}
              title="Delete trip: disables it in SWP and removes it from this data"
              aria-label="Delete trip"
            >
              {disabling ? <Spinner /> : <IconTrash />}
            </button>
          </div>
          {disableError && (
            <div className="trip-inspect__alert" role="alert">
              <strong>The trip was not deleted.</strong> {disableError}
            </div>
          )}
          <TripTimesEditor
            key={`${trip.trip_id}:${trip.departure}:${trip.arrival}`}
            sessionId={sessionId}
            tripKey={trip.trip_id}
            programId={programId}
            departure={trip.departure}
            arrival={trip.arrival}
            onSaved={(result) => {
              setTrip({ ...trip, departure: result.departure, arrival: result.arrival, segment_days: result.segment_days, edited: true });
              onTimesSaved(trip.trip_id, result);
            }}
          />
          <TripInspectView sessionId={sessionId} tripId={trip.trip_id} programId={programId} />
        </>
      )}
    </Modal>
  );
}
