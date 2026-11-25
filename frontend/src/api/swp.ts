import { API_BASE_URL, apiFetch } from "./apiFetch";

export class SwpApiError extends Error {}

export interface SwpTrip {
  trip_id: string;
  /** The numeric Trip ID of the SensiWatch export. */
  number: string | null;
  status: string;
  departure: string | null;
  arrival: string | null;
  created: string | null;
  updated: string | null;
  alarmed: boolean | null;
  template: string | null;
  trailer_id: string | null;
  product: string | null;
  origin: string | null;
  destination: string | null;
  carrier: string | null;
  /** Celsius, from the trip's temperature readings. */
  mean_temp: number | null;
  segment_days: number | null;
}

export interface SwpTripsResponse {
  program_id: string;
  total: number;
  status_counts: Record<string, number>;
  trips: SwpTrip[];
  /** Field names of one trip-list record (helps when a departure date is missing). */
  sample_fields: string[];
  /** When the list was fetched from SWP (ISO), and whether this answer reused that earlier fetch. */
  fetched_at: string;
  from_cache: boolean;
}

/** A change made in the app only (nothing is written back to SWP): status label, departure / arrival (ISO UTC). */
export interface TripEdit {
  status?: string;
  departure?: string;
  arrival?: string;
}
export type TripEdits = Record<string, TripEdit>;

export interface SwpLoadRequest {
  program_id: string | null;
  /** Made up by the page so it can follow this load's API calls with fetchProgress. */
  progress_id?: string;
  trip_ids: string[];
  sensors: string[];
  edits: TripEdits;
}

export interface SwpLoadResponse {
  session_id: string;
  filename: string;
  row_count: number;
  column_count: number;
  columns: string[];
  trip_ids: string[];
  /** false: the session holds the trips fetched so far and is completed in the background. */
  complete: boolean;
  loaded: number;
  total: number;
}

export interface SwpSessionTrip {
  /** The SWP trip GUID (Inspect is keyed by it); `trip_number` is the numeric Trip ID of the export. */
  trip_id: string;
  trip_number: string | null;
  status: string | null;
  departure: string | null;
  arrival: string | null;
  mean_temp: number | null;
  segment_days: number | null;
  sensors: string[];
  readings: number;
  gps_points: number;
  edited: boolean;
}

export interface SwpSensorSeries {
  sensor: string;
  serial_number: string | null;
  x: string[];
  y: number[];
}

export interface SwpMapPoint {
  lat: number;
  lng: number;
  time: string | null;
}

export interface SwpTripRaw {
  trip_id: string;
  series: SwpSensorSeries[];
  route: SwpMapPoint[];
  start: SwpMapPoint | null;
  end: SwpMapPoint | null;
  /** The trip's ideal temperature range (°C), when it has one. */
  limit_low: number | null;
  limit_high: number | null;
}

async function failure(response: Response, fallback: string): Promise<SwpApiError> {
  try {
    const body = await response.json();
    if (typeof body?.detail === "string") return new SwpApiError(body.detail);
  } catch {
    /* keep the fallback */
  }
  return new SwpApiError(`${fallback} (${response.status}).`);
}

/** Step 1: every trip of the program (empty program id = the backend's default). `refresh` skips its short-lived cache. */
export async function fetchAllTrips(programId: string, refresh = false, progressId?: string): Promise<SwpTripsResponse> {
  const query = new URLSearchParams();
  if (progressId) query.set("progress_id", progressId);
  if (programId.trim()) query.set("program_id", programId.trim());
  if (refresh) query.set("refresh", "true");
  const qs = query.toString();
  const response = await apiFetch(`${API_BASE_URL}/api/swp/trips${qs ? `?${qs}` : ""}`);
  if (!response.ok) throw await failure(response, "Could not fetch the trips from the SWP API");
  return response.json();
}

export interface SwpPrefetchStatus {
  total: number;
  done: number;
  failed: number;
  running: boolean;
  error: string | null;
  /** About how long each outstanding trip takes (the gap between calls divided over the keys). */
  seconds_per_trip: number;
}

/** Start fetching the details (call 4) of these trips in the background and report how far they are. Sending the same
 * ids again only reports (nothing is fetched twice), so it doubles as the way to poll. */
export async function startPrefetch(programId: string, tripIds: string[]): Promise<SwpPrefetchStatus> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/prefetch`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ program_id: programId || null, trip_ids: tripIds }),
  });
  if (!response.ok) throw await failure(response, "Could not start fetching the trip details");
  return response.json();
}

export interface SwpProgress {
  done: number;
  total: number;
  label: string;
  finished: boolean;
}

/** SWP API calls made so far / expected for the operation that was started with this progress id. */
export async function fetchProgress(progressId: string): Promise<SwpProgress> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/progress/${encodeURIComponent(progressId)}`);
  if (!response.ok) throw await failure(response, "Could not read the progress");
  return response.json();
}

/** Step 2: fetch the chosen trips in detail and open an audit session on them. */
export async function loadTrips(request: SwpLoadRequest): Promise<SwpLoadResponse> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/load`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
  if (!response.ok) throw await failure(response, "Could not load the trips");
  return response.json();
}

export interface SwpSessionStatus {
  complete: boolean;
  loaded: number;
  total: number;
  error: string | null;
}

export async function fetchSessionStatus(sessionId: string): Promise<SwpSessionStatus> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/${sessionId}/status`);
  if (!response.ok) throw await failure(response, "Could not read the loading status");
  return response.json();
}

export interface SwpAggregate {
  columns: string[];
  rows: Record<string, unknown>[];
  trips_ready: number;
  trips_total: number;
  saved_to: string | null;
}

/** The aggregate table (the Excel file's columns) for these trips, from the details fetched so far. No SWP call. */
export async function fetchAggregate(request: { program_id: string | null; trip_ids: string[]; sensors: string[]; edits: TripEdits }): Promise<SwpAggregate> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/aggregate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
  if (!response.ok) throw await failure(response, "Could not build the aggregate table");
  return response.json();
}

export async function fetchSessionTrips(sessionId: string): Promise<SwpSessionTrip[]> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/${sessionId}/trips`);
  if (!response.ok) throw await failure(response, "Could not list the trips");
  return response.json();
}

export interface SwpTimesResult {
  /** The new times as CET wall-clock text, as shown in the audit table. */
  departure: string | null;
  arrival: string | null;
  /** The same instants in UTC, the form the Trips page keeps its edits in. */
  departure_utc: string | null;
  arrival_utc: string | null;
  segment_days: number | null;
}

/** Change a trip's departure and / or arrival in this session's data (CET wall-clock "YYYY-MM-DDTHH:mm"). The app's
 * data changes; nothing is sent to SWP. */
export async function patchTripTimes(
  sessionId: string,
  tripKey: string,
  times: { departure?: string; arrival?: string }
): Promise<SwpTimesResult> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/${sessionId}/trips/${tripKey}/times`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(times),
  });
  if (!response.ok) throw await failure(response, "Could not change the times");
  return response.json();
}

export interface SwpWritebackStep {
  label: string;
  method: string;
  status: string;
}

export interface SwpWritebackResult {
  ok: boolean;
  error: string | null;
  steps: SwpWritebackStep[];
  /** What SWP holds after the write (read back, UTC), and whether it equals what was asked for. */
  swp_departure: string | null;
  swp_arrival: string | null;
  confirmed: boolean;
}

/** Whether the server may write times to SWP (SWP_WRITEBACK=1 on the server). */
export async function fetchWritebackEnabled(): Promise<boolean> {
  try {
    const response = await apiFetch(`${API_BASE_URL}/api/swp/writeback/enabled`);
    return response.ok && Boolean((await response.json()).enabled);
  } catch {
    return false;
  }
}

/** Send a trip's new departure and / or arrival (CET wall-clock "YYYY-MM-DDTHH:mm") to SWP itself. This changes the
 * real trip in SWP. */
export async function writeTripTimesToSwp(
  sessionId: string,
  tripKey: string,
  times: { departure?: string; arrival?: string },
  programId: string
): Promise<SwpWritebackResult> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/${sessionId}/trips/${tripKey}/writeback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...times, program_id: programId }),
  });
  if (!response.ok) throw await failure(response, "Could not write the times to SWP");
  return response.json();
}

export interface SwpArriveResult {
  ok: boolean;
  error: string | null;
  steps: SwpWritebackStep[];
  /** The arrival time that was sent (UTC). */
  arrival_utc: string;
  status_before: string;
  /** The status SWP reports after the write (read back). */
  status_after: string | null;
  /** SWP now reports the trip as Arrived. */
  confirmed: boolean;
}

/** Move an IN TRANSIT trip to Arrived in SWP by writing its arrival time (ISO; null = now). This changes the real trip in
 * SWP, and SWP has no call that takes an arrival time away again, so it cannot be undone from this app. */
export async function arriveTripInSwp(programId: string, tripId: string, arrival: string | null, progressId?: string): Promise<SwpArriveResult> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/trips/${encodeURIComponent(tripId)}/arrive`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ arrival, program_id: programId.trim() || null, progress_id: progressId }),
  });
  if (!response.ok) throw await failure(response, "Could not update the trip in SWP");
  return response.json();
}

export interface SwpDisableResult {
  ok: boolean;
  error: string | null;
  status_before: string;
  status_after: string | null;
  /** SWP now shows the trip as disabled. */
  confirmed: boolean;
  /** Rows of the trip taken out of the session's data (only once SWP confirmed). */
  removed_rows: number;
}

/** Disable ONE trip in SWP (it stays there, switched off); once SWP confirms, the trip leaves the session's data. Changes the real trip. */
export async function disableTripInSwp(sessionId: string, tripKey: string, programId: string, progressId?: string): Promise<SwpDisableResult> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/${sessionId}/trips/${encodeURIComponent(tripKey)}/disable`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ program_id: programId.trim() || null, progress_id: progressId }),
  });
  if (!response.ok) throw await failure(response, "Could not disable the trip in SWP");
  return response.json();
}

export async function fetchTripRaw(sessionId: string, tripId: string, programId = "", progressId?: string): Promise<SwpTripRaw> {
  const params = new URLSearchParams();
  if (programId.trim()) params.set("program_id", programId.trim());
  if (progressId) params.set("progress_id", progressId);
  const query = params.size > 0 ? `?${params}` : "";
  const response = await apiFetch(`${API_BASE_URL}/api/swp/${sessionId}/trips/${tripId}/raw${query}`);
  if (!response.ok) throw await failure(response, "Could not load the raw readings");
  return response.json();
}

/** The raw readings and route of one trip straight from SWP (no session needed): used to inspect an in-transit trip. */
export async function fetchTripRawLive(tripId: string, programId: string, progressId?: string): Promise<SwpTripRaw> {
  const params = new URLSearchParams();
  if (programId.trim()) params.set("program_id", programId.trim());
  if (progressId) params.set("progress_id", progressId);
  const query = params.size > 0 ? `?${params}` : "";
  const response = await apiFetch(`${API_BASE_URL}/api/swp/trips/${tripId}/live-raw${query}`);
  if (!response.ok) throw await failure(response, "Could not load the raw readings");
  return response.json();
}

/** Upload flow: ONLY the trips still in transit (one search; no arrived trips, no detail calls). */
export async function fetchInTransit(programId: string, progressId?: string): Promise<SwpTripsResponse> {
  const query = new URLSearchParams();
  if (progressId) query.set("progress_id", progressId);
  if (programId.trim()) query.set("program_id", programId.trim());
  const qs = query.toString();
  const response = await apiFetch(`${API_BASE_URL}/api/swp/in-transit${qs ? `?${qs}` : ""}`);
  if (!response.ok) throw await failure(response, "Could not fetch the in-transit trips from the SWP API");
  return response.json();
}

export interface SwpConvertedResult {
  added: number;
  row_count: number;
  skipped: string[];
}

/** Add the trips that were moved from in-transit to arrived to the uploaded session (their detail is fetched, one call each). */
export async function addConvertedTrips(
  sessionId: string,
  programId: string,
  arrivals: Record<string, string>,
  numbers: Record<string, string> = {},
  progressId?: string
): Promise<SwpConvertedResult> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/${sessionId}/add-converted`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ program_id: programId.trim() || null, trip_ids: Object.keys(arrivals), arrivals, numbers, progress_id: progressId }),
  });
  if (!response.ok) throw await failure(response, "Could not add the converted trips");
  const result: SwpConvertedResult = await response.json();
  if (result.skipped.length > 0) {
    throw new Error(`${result.skipped.length} converted trip(s) could not be added to the uploaded data (SWP could not find them again). Fetch the in-transit trips and try again.`);
  }
  return result;
}

export interface SwpOutlierDetails {
  /** The Trip IDs the segment / temperature outlier checks flag. */
  outlier_trips: string[];
  /** Of those, the ones whose detail was fetched from SWP now. */
  fetched: string[];
  already_had: number;
  failed: { trip: string; error: string }[];
}

/** Find the outlier trips of the session and fetch the detail of THOSE trips only. */
export async function fetchOutlierDetails(sessionId: string, programId: string, progressId?: string): Promise<SwpOutlierDetails> {
  const response = await apiFetch(`${API_BASE_URL}/api/swp/${sessionId}/outlier-details`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ program_id: programId.trim() || null, progress_id: progressId }),
  });
  if (!response.ok) throw await failure(response, "Could not fetch the outlier trips");
  return response.json();
}
