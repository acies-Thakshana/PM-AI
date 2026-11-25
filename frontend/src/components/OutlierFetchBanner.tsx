import { useContext, useEffect, useState } from "react";
import ApiProgress from "./ApiProgress";
import { fetchOutlierDetails } from "../api/swp";
import type { SwpOutlierDetails } from "../api/swp";
import { DataSourceContext } from "../context/plannerSkipped";
import { useStoredState } from "../state/sessionStore";
import "./ApiProgress.css";

type State = { status: "idle" | "running" | "done" | "error"; result: SwpOutlierDetails | null; error: string | null };
const IDLE: State = { status: "idle", result: null, error: null };

/** Upload mode, Planner page: finds the outlier trips of the uploaded data (the segment and temperature checks) and fetches the
 * detail of THOSE trips only from SWP. Every other trip stays unfetched until its Inspect is clicked on the Audit page. */
export default function OutlierFetchBanner({ sessionId, programId }: { sessionId: string | null; programId: string }) {
  const upload = useContext(DataSourceContext) === "upload";
  const [state, setState] = useStoredState<State>(`outlierFetch.${sessionId}`, IDLE);
  const [progressId, setProgressId] = useState<string | null>(null);

  const run = () => {
    if (!sessionId) return;
    setState({ status: "running", result: null, error: null });
    const id = crypto.randomUUID();
    setProgressId(id);
    fetchOutlierDetails(sessionId, programId, id)
      .then((result) => setState({ status: "done", result, error: null }))
      .catch((err) => setState({ status: "error", result: null, error: err instanceof Error ? err.message : "Could not fetch the outlier trips." }))
      .finally(() => setProgressId(null));
  };

  useEffect(() => {
    if (upload && sessionId && state.status === "idle") run();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [upload, sessionId]);

  if (!upload || !sessionId) return null;
  return (
    <div className="api-progress" role="status" aria-live="polite">
      <div className="api-progress__text">
        {state.status === "running" && <>Finding the outlier trips and fetching only their details from SWP (rate limited, so it can take a minute)…</>}
        {state.status === "done" && state.result && (
          <>
            <strong>{state.result.outlier_trips.length}</strong> outlier trip(s) found
            {state.result.outlier_trips.length > 0 && <> ({state.result.outlier_trips.slice(0, 8).join(", ")}{state.result.outlier_trips.length > 8 ? ", …" : ""})</>}
            ; details fetched from SWP for <strong>{state.result.fetched.length}</strong>
            {state.result.already_had > 0 && <>, {state.result.already_had} already held</>}.
            {state.result.failed.length > 0 && <> Could not fetch {state.result.failed.length}: {state.result.failed[0].error}</>}
          </>
        )}
        {state.status === "error" && <>Could not fetch the outlier trips: {state.error}</>}
      </div>
      {state.status === "running" && <ApiProgress progressId={progressId} fallback="Fetching the outlier trips" />}
      {(state.status === "error" || (state.status === "done" && (state.result?.failed.length ?? 0) > 0)) && (
        <button type="button" className="btn btn--secondary btn--small" onClick={run}>Try again</button>
      )}
    </div>
  );
}
