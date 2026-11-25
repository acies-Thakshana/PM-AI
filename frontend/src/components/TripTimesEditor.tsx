import { useEffect, useState } from "react";
import { fetchWritebackEnabled, patchTripTimes, writeTripTimesToSwp } from "../api/swp";
import type { SwpTimesResult } from "../api/swp";
import { toInputValue } from "../utils/swpTrips";
import "./TripTimesEditor.css";

interface TripTimesEditorProps {
  sessionId: string;
  tripKey: string;
  /** The SWP program the trip belongs to (needed to write to SWP). */
  programId: string;
  departure: string | null;
  arrival: string | null;
  /** Called after the change was saved, with the new times. */
  onSaved: (result: SwpTimesResult) => void;
}

/** Departure and arrival time (CET) of one trip, editable. "Save times" changes the trip's times and segment length in
 * the audit data only. "Send to SWP" (shown when the server allows it) also writes them to the trip in SWP. */
export default function TripTimesEditor({ sessionId, tripKey, programId, departure, arrival, onSaved }: TripTimesEditorProps) {
  const [draft, setDraft] = useState({ departure: toInputValue(departure), arrival: toInputValue(arrival) });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [writeback, setWriteback] = useState(false);
  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    fetchWritebackEnabled().then((on) => live && setWriteback(on));
    return () => {
      live = false;
    };
  }, []);

  const changed = draft.departure !== toInputValue(departure) || draft.arrival !== toInputValue(arrival);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const times: { departure?: string; arrival?: string } = {};
      if (draft.departure && draft.departure !== toInputValue(departure)) times.departure = draft.departure;
      if (draft.arrival && draft.arrival !== toInputValue(arrival)) times.arrival = draft.arrival;
      onSaved(await patchTripTimes(sessionId, tripKey, times));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not change the times.");
    } finally {
      setSaving(false);
    }
  };

  const sendToSwp = async () => {
    // Both fields are sent as shown: the server compares them with what SWP holds and writes only what differs. The
    // app's own copy may already carry an earlier "Save times", so "changed" here says nothing about SWP.
    const times: { departure?: string; arrival?: string } = {};
    if (draft.departure) times.departure = draft.departure;
    if (draft.arrival) times.arrival = draft.arrival;
    const what = [times.departure && `departure ${times.departure}`, times.arrival && `arrival ${times.arrival}`]
      .filter(Boolean)
      .join(" and ");
    if (!window.confirm(`Write ${what} (CET) to this trip in SWP?\n\nThis changes the real trip in SWP.`)) return;
    setSending(true);
    setError(null);
    setSent(null);
    try {
      const result = await writeTripTimesToSwp(sessionId, tripKey, times, programId);
      if (!result.ok) {
        setError(result.error ?? "SWP refused the change.");
        return;
      }
      if (!result.confirmed) {
        setSent("SWP accepted the call, but the trip it returns does not show the new time(s) yet. Check the trip in SWP.");
        return;
      }
      setSent(
        result.steps.length === 0
          ? "SWP already holds these times; nothing was sent."
          : "Written to SWP and confirmed by reading the trip back."
      );
      onSaved(await patchTripTimes(sessionId, tripKey, times)); // keep this app's data in step with SWP
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not write the times to SWP.");
    } finally {
      setSending(false);
    }
  };

  return (
    <div className="trip-times">
      <label className="trip-times__field">
        <span>Departure (CET)</span>
        <input type="datetime-local" value={draft.departure} onChange={(e) => setDraft({ ...draft, departure: e.target.value })} />
      </label>
      <label className="trip-times__field">
        <span>Arrival (CET)</span>
        <input type="datetime-local" value={draft.arrival} onChange={(e) => setDraft({ ...draft, arrival: e.target.value })} />
      </label>
      <button type="button" className="btn btn--primary btn--small" onClick={save} disabled={!changed || saving}>
        {saving ? "Saving…" : "Save times"}
      </button>
      {writeback && (
        <button type="button" className="btn btn--secondary btn--small" onClick={sendToSwp} disabled={!(draft.departure || draft.arrival) || saving || sending}>
          {sending ? "Sending…" : "Send to SWP"}
        </button>
      )}
      <span className="trip-times__hint">
        {writeback
          ? "Save times changes this app's data only; Send to SWP changes the trip in SWP."
          : "Changes this app's data only; nothing is sent to SWP."}
      </span>
      {sent && <span className="trip-times__hint">{sent}</span>}
      {error && <span className="trip-times__error">{error}</span>}
    </div>
  );
}
