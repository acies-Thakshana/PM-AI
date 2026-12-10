import { Spinner } from "../components/ThinkingLoader";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import Header from "../components/Header";
import { IconChevronLeft } from "../components/icons";
import SourceSelect from "../components/SourceSelect";
import FileUploadCard from "../components/FileUploadCard";
import ExtraFilesCard from "../components/ExtraFilesCard";
import AudienceSelect from "../components/AudienceSelect";
import { saveProfile } from "../api/planner";
import type { AudienceId } from "../api/planner";
import StepIndicator from "../components/StepIndicator";
import ClientBriefInput from "../components/ClientBriefInput";
import SwpConfigPanel from "../components/SwpConfigPanel";
import { UPLOAD_SLOTS, AUDITED_SLOTS, isAudited } from "../constants/uploadSlots";
import type { UploadSlotId } from "../types/upload";
import type { FilesState } from "../App";
import type { BriefState } from "../components/ClientBriefInput";
import type { SwpTripsResponse, TripEdits } from "../api/swp";
import { addConvertedTrips, loadTrips } from "../api/swp";
import InTransitPanel from "../components/InTransitPanel";
import ApiProgress from "../components/ApiProgress";
import { selectedTrips } from "../utils/swpTrips";
import type { SwpConfigState } from "../utils/swpTrips";
import { uploadWithExtraFiles } from "../api/audit";
import { finalizeBrief } from "../api/brief";
import { useChat } from "../chat/ChatProvider";
import { briefQuality } from "../chat/rules";
import { CONFIGURE_LOAD_KEY, CONFIGURE_STATUS_KEY, NOT_READY } from "../chat/signals";
import type { ConfigureStatus } from "../chat/signals";
import { useStoredState } from "../state/sessionStore";
import { hasBrief } from "../context/plannerSkipped";
import type { TripDataState } from "../context/tripData";
import type { DataSource } from "../context/plannerSkipped";
import "./UploadPage.css";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";

type ErrorsState = Partial<Record<UploadSlotId, string>>;

// Bundled example files (see backend/data/samples/, served statically at /samples/* by main.py) for the
// "Add all samples" button in upload mode. Not every slot has a sample; the additional data files are left for the user.
const SAMPLE_FILES: { id: UploadSlotId; filename: string; mimeType: string; fallback?: { filename: string; mimeType: string } }[] = [
  // the current SensiWatch sample export (247 trips)
  { id: "sensiwatch", filename: "sensiwatch_sample.xlsx", mimeType: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" },
  { id: "customerKpis", filename: "customer_kpi_profile_sample.json", mimeType: "application/json" },
  { id: "analysisProfile", filename: "analysis_profile_sample.json", mimeType: "application/json" },
];

// The API mode brings the trip data in itself; the two JSON profiles are files in both modes.
const PROFILE_SLOTS = UPLOAD_SLOTS.filter((s) => !isAudited(s.id));

interface UploadPageProps {
  files: FilesState;
  /** Extra data files (up to three) joined onto the SensiWatch export by a shared id column. */
  extraFiles: File[];
  onExtraFilesChange: (files: File[]) => void;
  /** Who the report is for: kept with the session, and it shapes the suggested analyses. */
  audience: AudienceId | null;
  onAudienceChange: (audience: AudienceId | null) => void;
  brief: BriefState;
  dataSource: DataSource;
  onSourceChange: (source: DataSource) => void;
  config: SwpConfigState;
  onConfigChange: (config: SwpConfigState) => void;
  trips: SwpTripsResponse | null;
  onTripsChange: (trips: SwpTripsResponse | null) => void;
  edits: TripEdits;
  onEditsChange: (edits: TripEdits) => void;
  /** The arrived trips were loaded from the store into one audit session. */
  onLoadComplete: (sessionId: string, label: File, signature: string, status: TripDataState) => void;
  onSelect: (id: UploadSlotId, file: File) => void;
  onRemove: (id: UploadSlotId) => void;
  onClearAll: () => void;
  onBriefChange: (state: BriefState) => void;
  onUploadComplete: (sessionIds: Partial<Record<UploadSlotId, string>>, briefSignature: string) => void;
  /** The sessions already created from the files now selected (cleared whenever a file changes). */
  uploadedSessionIds: Partial<Record<UploadSlotId, string>>;
  uploadedBriefSignature: string | null;
}

/** The "Configure (SWP API)" tab is greyed out for now: set to true to switch it on. */
const SHOW_SWP_CONFIGURE = false;

export default function UploadPage({
  files,
  extraFiles,
  onExtraFilesChange,
  audience,
  onAudienceChange,
  brief,
  dataSource,
  onSourceChange,
  config,
  onConfigChange,
  trips,
  onTripsChange,
  edits,
  onEditsChange,
  onLoadComplete,
  onSelect,
  onRemove,
  onClearAll,
  onBriefChange,
  onUploadComplete,
  uploadedSessionIds,
  uploadedBriefSignature,
}: UploadPageProps) {
  const navigate = useNavigate();
  const chat = useChat();
  const [errors, setErrors] = useState<ErrorsState>({});
  const [highlighted, setHighlighted] = useState<UploadSlotId | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [briefError, setBriefError] = useState<string | undefined>();
  const [programError, setProgramError] = useState<string | undefined>();
  const [samplesLoading, setSamplesLoading] = useState(false);
  const [progressId, setProgressId] = useState<string | null>(null);
  // Upload mode: in-transit trips moved to arrived (trip GUID -> arrival UTC). Only these are added to the uploaded file.
  const [converted, setConverted] = useStoredState<Record<string, string>>("inTransit.converted", {});
  const [convertedNumbers, setConvertedNumbers] = useStoredState<Record<string, string>>("inTransit.numbers", {});   // trip GUID -> numeric Trip ID
  const cardRefs: Partial<Record<UploadSlotId, HTMLDivElement | null>> = {};

  const apiMode = dataSource === "api";
  // Only trips fetched for the program id now typed count.
  const tripsForProgram = trips && trips.program_id === config.programId.trim() ? trips : null;
  // Only arrived trips go on (counting status changes made here).
  const chosen = selectedTrips(tripsForProgram, config, edits);
  const apiReady =
    !!tripsForProgram && chosen.length > 0 &&
    config.sensors.some((s) => s === "Temperature" || s === "Light");

  const handleSelect = (id: UploadSlotId, file: File) => {
    onSelect(id, file);
    setErrors((prev) => ({ ...prev, [id]: undefined }));
  };

  const handleAddAllSamples = async () => {
    setSamplesLoading(true);
    setUploadError(null);
    try {
      // in Configure (API) mode only the two optional profiles take a file
      const wanted = apiMode ? SAMPLE_FILES.filter((s) => s.id === "customerKpis" || s.id === "analysisProfile") : SAMPLE_FILES;
      const loaded = await Promise.all(
        wanted.map(async ({ id, filename, mimeType, fallback }) => {
          let response = await fetch(`${API_BASE_URL}/samples/${filename}`);
          let name = filename;
          let type = mimeType;
          // a server that has not been updated yet lacks the newer sample: use the original one instead of failing
          if (response.status === 404 && fallback) {
            name = fallback.filename;
            type = fallback.mimeType;
            response = await fetch(`${API_BASE_URL}/samples/${name}`);
          }
          if (!response.ok) throw new Error(`Could not load sample "${name}" (${response.status}).`);
          const blob = await response.blob();
          return { id, file: new File([blob], name, { type }) };
        })
      );
      for (const { id, file } of loaded) handleSelect(id, file);
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Could not load the sample files.");
    } finally {
      setSamplesLoading(false);
    }
  };

  // The audience is saved with the session the Planner reads. Best effort: the Planner page asks for it again when it is missing.
  const saveAudience = async (sessionId: string | undefined) => {
    if (!sessionId || !audience) return;
    try {
      await saveProfile(sessionId, { audience });
    } catch (err) {
      console.warn("Could not save the audience:", err instanceof Error ? err.message : err);
    }
  };

  // With a brief the Planner is next. It reads the assistant's interview when it runs, so that is saved with the
  // session first. Without a brief there is nothing to plan: straight to the data audit.
  const goOn = async (plannerSessionId: string | undefined) => {
    await saveAudience(plannerSessionId);
    if (!hasBrief(brief)) {
      navigate("/audit");
      return;
    }
    if (plannerSessionId) await chat.persistInterview(plannerSessionId);
    navigate("/planner");
  };

  const checkBrief = (): boolean => {
    // Empty, or nothing a brief could be made of ("xxx"). Whether a short brief is a real one is for the assistant to ask.
    const problem = !brief.rawText.trim()
      ? "Client brief is required."
      : briefQuality(brief.rawText) === "junk"
        ? "That doesn't look like a client brief. Say what the client needs: which shipments to look at and what to find out."
        : undefined;
    setBriefError(problem);
    if (problem) window.scrollTo({ top: 0, behavior: "smooth" });
    return !problem;
  };

  // API mode: load the chosen arrived trips (from the store, no API calls for trips already fetched) and go on.
  const handleContinueApi = async () => {
    if (!checkBrief() || !apiReady) return;
    const ids = chosen.map((t) => t.trip_id);
    // Same choices and the same brief as the session we already have: carry on with it instead of loading (and
    // planning) all over again.
    const signature = JSON.stringify([brief.rawText, brief.finalText, config.programId, config.sensors, ids, edits]);
    if (uploadedSessionIds.sensiwatch && signature === uploadedBriefSignature) {
      await goOn(uploadedSessionIds.sensiwatch);
      return;
    }
    setUploading(true);
    setUploadError(null);
    const progress = crypto.randomUUID();
    setProgressId(progress);
    try {
      const loaded = await loadTrips({
        program_id: config.programId.trim() || null,
        progress_id: progress,
        trip_ids: ids,
        sensors: config.sensors,
        edits: Object.fromEntries(ids.filter((id) => edits[id]).map((id) => [id, edits[id]])),
      });
      // The Planner and the later steps only look at the file's name, so a stand-in carries the label.
      const label = new File([], loaded.filename);
      await finalizeBrief(brief, { ...files, sensiwatch: label }, [loaded.session_id]);
      onLoadComplete(loaded.session_id, label, signature, { ready: loaded.complete, loaded: loaded.loaded, total: loaded.total, error: null });
      await goOn(loaded.session_id);
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Could not load the trips. Is the backend running?");
    } finally {
      setUploading(false);
      setProgressId(null);
    }
  };

  const handleContinueUpload = async () => {
    const nextErrors: ErrorsState = {};
    for (const slot of UPLOAD_SLOTS) {
      if (slot.required && !files[slot.id]) nextErrors[slot.id] = `${slot.title} is required.`;
    }
    setErrors(nextErrors);
    const programProblem = !config.programId.trim() ? "Program ID is required." : undefined;
    setProgramError(programProblem);
    if (!checkBrief() || Object.keys(nextErrors).length > 0 || programProblem) return;

    // Same files and the same brief as the sessions we already have: carry on with them. Uploading again
    // would create new sessions and run the Planner (and everything after it) all over again.
    const briefSignature = `${brief.rawText} ${brief.finalText} ${config.programId.trim()} ${extraFiles.map((f) => `${f.name}:${f.size}`).join(",")}`;
    const haveSessions = AUDITED_SLOTS.some((id) => uploadedSessionIds[id]);
    const allUploaded = AUDITED_SLOTS.every((id) => !files[id] || uploadedSessionIds[id]);
    if (haveSessions && allUploaded && briefSignature === uploadedBriefSignature) {
      await goOn(uploadedSessionIds.sensiwatch);
      return;
    }

    setUploading(true);
    setUploadError(null);
    try {
      const sessionIds: Partial<Record<UploadSlotId, string>> = {};
      for (const id of AUDITED_SLOTS) {
        const file = files[id];
        if (!file) continue;
        // The extra files are linked to the SensiWatch export here, so everything after this works on one combined table.
        const result = await uploadWithExtraFiles(id, file, id === "sensiwatch" ? extraFiles : [], config.programId.trim());
        sessionIds[id] = result.session_id;
        if (result.merge_summary.length) {
          chat.announce(`I joined your additional files onto the shipment data. ${result.merge_summary.join(" ")}`);
        }
        // the trips moved from in-transit to arrived join the uploaded arrived trips (their detail is fetched, one call each)
        if (id === "sensiwatch" && Object.keys(converted).length > 0) {
          const moved = crypto.randomUUID();
          setProgressId(moved);
          await addConvertedTrips(result.session_id, config.programId, converted, convertedNumbers, moved);
          setProgressId(null);
        }
      }
      const sessionIdsList = Object.values(sessionIds).filter((s): s is string => Boolean(s));
      if (sessionIdsList.length > 0) await finalizeBrief(brief, files, sessionIdsList, extraFiles);

      onUploadComplete(sessionIds, briefSignature);
      await goOn(sessionIds.sensiwatch);
    } catch (err: unknown) {
      setUploadError(err instanceof Error ? err.message : "Upload failed. Is the backend running?");
    } finally {
      setUploading(false);
    }
  };

  const handleContinue = apiMode ? handleContinueApi : handleContinueUpload;
  const continueLabel = apiMode ? "Load Arrived Trips & Continue" : "Upload & Continue";
  const continueDisabled = uploading || (apiMode && !apiReady);

  // The assistant offers "Load & continue" in the chat: it needs to know whether that can be pressed (and what is
  // missing when not), and its press comes back here as a counter that goes up.
  const missing = !brief.rawText.trim()
    ? "Add the client brief first."
    : briefQuality(brief.rawText) === "junk"
      ? "The client brief does not look like a brief yet."
      : apiMode
        ? !tripsForProgram
          ? "Fetch the program's trips first."
          : chosen.length === 0
            ? "No arrived trips are selected yet."
            : !apiReady
              ? "Check the sensors and the number of trips."
              : ""
        : UPLOAD_SLOTS.some((s) => s.required && !files[s.id])
          ? "Add the required files first."
          : !config.programId.trim()
            ? "Enter the Program ID first."
            : "";
  const [, setConfigureStatus] = useStoredState<ConfigureStatus>(CONFIGURE_STATUS_KEY, NOT_READY);
  useEffect(() => {
    setConfigureStatus({ canContinue: !continueDisabled && !missing, label: uploading ? "Loading…" : continueLabel, hint: uploading ? "" : missing });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [continueDisabled, missing, uploading, continueLabel]);
  const [loadRequest] = useStoredState<number>(CONFIGURE_LOAD_KEY, 0);
  const seenLoadRequest = useRef(loadRequest);
  useEffect(() => {
    if (loadRequest === seenLoadRequest.current) return;
    seenLoadRequest.current = loadRequest;
    if (!continueDisabled && !missing) void handleContinue();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loadRequest]);

  // A full page load (not a router navigation) so the app starts completely fresh on the Get Started page.
  const handleBack = () => window.location.assign("/");

  const handleJumpTo = (id: UploadSlotId) => {
    cardRefs[id]?.scrollIntoView({ behavior: "smooth", block: "center" });
    setHighlighted(id);
    setTimeout(() => setHighlighted((prev) => (prev === id ? null : prev)), 1600);
  };

  const selectedCount = Object.values(files).filter(Boolean).length;
  const slots = apiMode ? PROFILE_SLOTS : UPLOAD_SLOTS;

  const buttons = (
    <div className="upload-page__buttons">
      <button
        type="button"
        className="btn btn--secondary"
        onClick={handleAddAllSamples}
        disabled={uploading || samplesLoading}
        title={apiMode
          ? "Fills the Customer KPI Profile and Analysis Profile with bundled example files."
          : "Fills every slot with a bundled example file, so you can skip hunting one down each time you try the app."}
      >
        {samplesLoading ? <><Spinner />Loading samples…</> : apiMode ? "Add sample profiles" : "Add all samples"}
      </button>
      <button type="button" className="btn btn--secondary" onClick={onClearAll} disabled={uploading}>
        Clear All
      </button>
      <button type="button" className="btn btn--primary" onClick={handleContinue} disabled={continueDisabled}>
        {uploading ? <><Spinner />{apiMode ? "Loading…" : "Uploading…"}</> : continueLabel}
      </button>
    </div>
  );

  return (
    <div className="upload-page">
      <Header subtitle="Data Configuration" />
      <main className="upload-page__main">
        <StepIndicator current={1} />

        <ClientBriefInput
          value={brief}
          error={briefError}
          onChange={(state) => {
            setBriefError(undefined);
            onBriefChange(state);
          }}
        />

        <section className="upload-page__audience" aria-label="Report audience">
          <h2 className="upload-page__subheading">Who is the report for?</h2>
          <p className="upload-page__lede">
            Optional. It decides which analyses are suggested: Quality gets a strict look at temperature excursions, Logistics gets transit
            times and cost drivers, Senior Management gets the big picture.
          </p>
          <AudienceSelect value={audience} onChange={onAudienceChange} disabled={uploading} />
        </section>

        <div className="upload-page__intro">
          <h1 className="upload-page__heading">Source Data</h1>
          <div className="source-toggle" role="tablist" aria-label="Where the trip data comes from">
            {(["upload", "api"] as const).map((mode) => (
              <button
                key={mode}
                type="button"
                role="tab"
                aria-selected={dataSource === mode}
                className={`source-toggle__option${dataSource === mode ? " source-toggle__option--active" : ""}`}
                onClick={() => onSourceChange(mode)}
                disabled={uploading || (mode === "api" && !SHOW_SWP_CONFIGURE)}
                title={mode === "api" && !SHOW_SWP_CONFIGURE ? "Switched off for now" : undefined}
              >
                {mode === "api" ? "Configure (SWP API)" : "Upload files"}
              </button>
            ))}
          </div>
          <p className="upload-page__lede">
            {apiMode
              ? "Trip data is pulled from the SWP API. All trips of the program are fetched first; choose the arrival dates, the sensors and the trips to bring in. Nothing is written back to SWP."
              : "Provide the SensiWatch export and a client brief to begin. Additional data files (up to three, such as sensor logs or device tables), the Customer KPI Profile and the Analysis Profile are optional. The additional files are linked to the SensiWatch export by a shared column such as trip id or serial number, and the combined data goes through the data audit, features and analyses."}
          </p>
        </div>

        {!apiMode && (
          <div className="upload-page__program">
            <label className="upload-page__program-label" htmlFor="upload-program-id">Program ID</label>
            <input
              id="upload-program-id"
              className="swp-field__input"
              type="text"
              placeholder="e.g. 651"
              value={config.programId}
              maxLength={64}
              onChange={(e) => {
                setProgramError(undefined);
                onConfigChange({ ...config, programId: e.target.value });
              }}
              disabled={uploading}
            />
            <span className="swp-field__hint">The project this data belongs to. People working on the same program ID can see each other's shared analyses.</span>
            {programError && <span className="upload-page__program-error">{programError}</span>}
          </div>
        )}

        {!apiMode && (
          <div className="upload-page__search-row">
            <SourceSelect files={files} onSelect={handleJumpTo} />
          </div>
        )}

        {uploadError && <div className="upload-page__error">{uploadError}</div>}
        {uploading && (apiMode || progressId) && <ApiProgress progressId={progressId} fallback={apiMode ? "Starting…" : "Fetching the moved trips from SWP…"} />}

        {apiMode && (
          <SwpConfigPanel
            config={config}
            onConfigChange={onConfigChange}
            trips={trips}
            onTripsChange={onTripsChange}
            edits={edits}
            onEditsChange={onEditsChange}
            disabled={uploading}
          />
        )}

        {!apiMode && (
          <InTransitPanel
            config={config}
            onConfigChange={onConfigChange}
            converted={converted}
            onConvertedChange={setConverted}
            numbers={convertedNumbers}
            onNumbersChange={setConvertedNumbers}
            disabled={uploading}
          />
        )}

        {apiMode && <h2 className="upload-page__subheading">Optional profiles</h2>}

        <div className="upload-page__grid">
          {slots.map((slot) => (
            <div
              key={slot.id}
              ref={(el) => {
                cardRefs[slot.id] = el;
              }}
            >
              <FileUploadCard
                config={slot}
                file={files[slot.id]}
                error={errors[slot.id]}
                highlighted={highlighted === slot.id}
                onSelect={(file) => handleSelect(slot.id, file)}
                onRemove={() => onRemove(slot.id)}
              />
            </div>
          ))}
          {!apiMode && (
            <ExtraFilesCard
              files={extraFiles}
              disabled={uploading}
              onAdd={(added) => onExtraFilesChange([...extraFiles, ...added])}
              onRemove={(i) => onExtraFilesChange(extraFiles.filter((_, j) => j !== i))}
            />
          )}
        </div>

        {/* The one action bar of the page: it stays at the bottom of the window while the PM scrolls. */}
        <div className="upload-page__actions upload-page__actions--bottom">
          <div className="upload-page__left">
            <button type="button" className="btn btn--secondary" onClick={handleBack} disabled={uploading}>
              <IconChevronLeft /> Back
            </button>
            <span className={`upload-page__count${(apiMode ? chosen.length : selectedCount) === 0 ? " upload-page__count--empty" : ""}`}>
              {apiMode ? `${chosen.length} arrived trip(s) selected` : `${selectedCount} of ${UPLOAD_SLOTS.length} files selected`}
            </span>
          </div>
          {buttons}
        </div>
      </main>
    </div>
  );
}
