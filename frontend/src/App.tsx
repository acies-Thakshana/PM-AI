import { DataSourceContext, PlannerSkippedContext, hasBrief } from "./context/plannerSkipped";
import type { DataSource } from "./context/plannerSkipped";
import { useEffect, useRef, useState } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import WelcomePage from "./pages/WelcomePage";
import UploadPage from "./pages/UploadPage";
import PlannerPage from "./pages/PlannerPage";
import AuditPage from "./pages/AuditPage";
import FeaturesPage from "./pages/FeaturesPage";
import AnalysisPage from "./pages/AnalysisPage";
import ReportPage from "./pages/ReportPage";
import { AuditApiError, resolveIssue, reuploadCorrected, revertIssue, runAudit } from "./api/audit";
import type { AuditReport as AuditReportData } from "./api/audit";
import { isAudited } from "./constants/uploadSlots";
import type { UploadSlotId } from "./types/upload";
import { resetAllState, resetDownstreamState } from "./state/sessionStore";
import { EMPTY_BRIEF } from "./components/ClientBriefInput";
import type { BriefState } from "./components/ClientBriefInput";
import { fetchSessionStatus } from "./api/swp";
import type { SwpTimesResult, SwpTripsResponse, TripEdits } from "./api/swp";
import { TripDataContext } from "./context/tripData";
import type { TripDataState } from "./context/tripData";
import { EMPTY_SWP_CONFIG } from "./utils/swpTrips";
import { ChatProvider } from "./chat/ChatProvider";
import ChatPanel from "./components/ChatPanel";
import AirTooltipLayer from "./components/AirTooltipLayer";
import type { AudienceId } from "./api/planner";
import type { SwpConfigState } from "./utils/swpTrips";

export type FilesState = Record<UploadSlotId, File | null>;
export type UploadedSessionIdsState = Partial<Record<UploadSlotId, string>>;
export type AuditReportsState = Partial<Record<UploadSlotId, AuditReportData>>;
export type AuditLoadingState = Partial<Record<UploadSlotId, boolean>>;
export type AuditErrorsState = Partial<Record<UploadSlotId, string>>;
export type ResolvingState = Partial<Record<UploadSlotId, string>>;
export type { BriefState };

export type { SwpConfigState };

const EMPTY_FILES: FilesState = {
  sensiwatch: null,
  customerKpis: null,
  analysisProfile: null,
};

function App() {
  const [files, setFiles] = useState<FilesState>(EMPTY_FILES);
  // Extra data files (up to three) joined onto the SensiWatch export by a shared id column when the files are uploaded.
  const [extraFiles, setExtraFiles] = useState<File[]>([]);
  // Who the report is for (Quality, Logistics, Senior Management): chosen on the upload page, saved with the session.
  const [audience, setAudience] = useState<AudienceId | null>(null);
  const [brief, setBrief] = useState<BriefState>(EMPTY_BRIEF);
  const [dataSource, setDataSource] = useState<DataSource>("upload");
  // The Program ID entered on the first page is used by every later SWP call (Inspect, outlier details, ...); it is
  // remembered in this browser so a reload does not lose it.
  const [swpConfig, setSwpConfig] = useState<SwpConfigState>(() => {
    try {
      return { ...EMPTY_SWP_CONFIG, programId: localStorage.getItem("swp.programId") ?? "" };
    } catch {
      return EMPTY_SWP_CONFIG;
    }
  });
  useEffect(() => {
    try {
      localStorage.setItem("swp.programId", swpConfig.programId);
    } catch {
      /* storage unavailable: the id then lives only in memory */
    }
  }, [swpConfig.programId]);
  // The program's trip list (fetched on the Configure page) and the changes made to trips in the app.
  const [swpTrips, setSwpTrips] = useState<SwpTripsResponse | null>(null);
  const [tripEdits, setTripEdits] = useState<TripEdits>({});
  const [uploadedSessionIds, setUploadedSessionIds] = useState<UploadedSessionIdsState>({});
  const [plannerSessionId, setPlannerSessionId] = useState<string | null>(null);
  // The brief text the current sessions were created with: coming back to Upload with the same files
  // and the same brief continues with those sessions instead of uploading (and planning) all over again.
  const [uploadedBriefSignature, setUploadedBriefSignature] = useState<string | null>(null);
  const [auditReports, setAuditReports] = useState<AuditReportsState>({});
  const [auditLoading, setAuditLoading] = useState<AuditLoadingState>({});
  const [auditErrors, setAuditErrors] = useState<AuditErrorsState>({});
  const [resolvingIssueId, setResolvingIssueId] = useState<ResolvingState>({});
  const [reuploadingSensiwatch, setReuploadingSensiwatch] = useState(false);
  const [reuploadError, setReuploadError] = useState<string | null>(null);

  // After a load from SWP the session first holds the trips fetched so far; the rest arrive in the background.
  const [tripData, setTripData] = useState<TripDataState>({ ready: true, loaded: 0, total: 0, error: null });
  const sensiwatchSession = uploadedSessionIds.sensiwatch;
  useEffect(() => {
    if (!sensiwatchSession || tripData.ready || tripData.error) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = async () => {
      try {
        const s = await fetchSessionStatus(sensiwatchSession);
        if (!live) return;
        setTripData({ ready: s.complete, loaded: s.loaded, total: s.total, error: s.error });
        if (!s.complete && !s.error) timer = setTimeout(tick, 2000);
      } catch {
        if (live) timer = setTimeout(tick, 4000); // a missed poll is fine
      }
    };
    timer = setTimeout(tick, 1000);
    return () => {
      live = false;
      if (timer) clearTimeout(timer);
    };
  }, [sensiwatchSession, tripData.ready, tripData.error]);

  const plannerSkipped = !hasBrief(brief);

  // Always-current session ids, so an async audit/resolve/revert that finishes
  // after its file was replaced or removed can tell its result is stale and drop it.
  const sessionIdsRef = useRef<UploadedSessionIdsState>({});
  sessionIdsRef.current = uploadedSessionIds;

  // Files were uploaded (the other way to bring data in): one session per audited file.
  const handleUploadComplete = (sessionIds: UploadedSessionIdsState, briefSignature: string) => {
    resetAllState();
    setUploadedBriefSignature(briefSignature);
    setUploadedSessionIds(sessionIds);
    setPlannerSessionId(sessionIds.sensiwatch ?? null);
  };

  // Switching between API and upload: whatever was loaded the other way is dropped (brief, profiles and
  // the API configuration stay).
  const handleSourceChange = (source: DataSource) => {
    if (source === dataSource) return;
    resetAllState();
    setTripData({ ready: true, loaded: 0, total: 0, error: null });
    setDataSource(source);
    setExtraFiles([]);
    setFiles((prev) => ({ ...prev, sensiwatch: null }));
    setUploadedSessionIds({});
    setUploadedBriefSignature(null);
    setPlannerSessionId(null);
    setAuditReports({});
    setAuditErrors({});
    setAuditLoading({});
    setResolvingIssueId({});
  };

  // The trips were loaded from the SWP API into one session. `label` is a stand-in "file" that only
  // carries the source's name for the pages that show it.
  const handleLoadComplete = (sessionId: string, label: File, signature: string, status: TripDataState) => {
    resetAllState();
    setTripData(status);
    setFiles((prev) => ({ ...prev, sensiwatch: label }));
    setUploadedBriefSignature(signature);
    setUploadedSessionIds({ sensiwatch: sessionId });
    setPlannerSessionId(sessionId);
    setAuditReports({});
    setAuditErrors({});
    setAuditLoading({});
    setResolvingIssueId({});
  };

  // Resolves to the report (null when the audit failed or its file was replaced meanwhile) so the assistant's
  // build can carry on from it.
  const handleRunAudit = async (id: UploadSlotId): Promise<AuditReportData | null> => {
    const sessionId = uploadedSessionIds[id];
    if (!sessionId) return null;
    setAuditLoading((prev) => ({ ...prev, [id]: true }));
    setAuditErrors((prev) => ({ ...prev, [id]: undefined }));
    try {
      const report = await runAudit(sessionId);
      if (sessionIdsRef.current[id] !== sessionId) return null;
      setAuditReports((prev) => ({ ...prev, [id]: report }));
      return report;
    } catch (err) {
      if (sessionIdsRef.current[id] !== sessionId) return null;
      setAuditErrors((prev) => ({
        ...prev,
        [id]: err instanceof AuditApiError ? err.message : "Could not run the data audit. Is the backend running?",
      }));
      return null;
    } finally {
      setAuditLoading((prev) => ({ ...prev, [id]: false }));
    }
  };

  const handleSelect = (id: UploadSlotId, file: File) => {
    setFiles((prev) => ({ ...prev, [id]: file }));
    if (isAudited(id)) {
      resetAllState();
      setUploadedSessionIds((prev) => ({ ...prev, [id]: undefined }));
      setAuditReports((prev) => ({ ...prev, [id]: undefined }));
      setAuditErrors((prev) => ({ ...prev, [id]: undefined }));
      setAuditLoading((prev) => ({ ...prev, [id]: false }));
      setResolvingIssueId((prev) => ({ ...prev, [id]: undefined }));
    }
  };

  // The shipment table is built from the SensiWatch file plus these files: changing them starts the data over.
  const handleExtraFilesChange = (next: File[]) => {
    resetAllState();
    setExtraFiles(next);
    setUploadedSessionIds((prev) => ({ ...prev, sensiwatch: undefined }));
    setAuditReports((prev) => ({ ...prev, sensiwatch: undefined }));
    setAuditErrors((prev) => ({ ...prev, sensiwatch: undefined }));
    setAuditLoading((prev) => ({ ...prev, sensiwatch: false }));
    setResolvingIssueId((prev) => ({ ...prev, sensiwatch: undefined }));
  };

  const handleRemove = (id: UploadSlotId) => {
    resetAllState();
    setFiles((prev) => ({ ...prev, [id]: null }));
    setUploadedSessionIds((prev) => ({ ...prev, [id]: undefined }));
    setAuditReports((prev) => ({ ...prev, [id]: undefined }));
    setAuditErrors((prev) => ({ ...prev, [id]: undefined }));
    setAuditLoading((prev) => ({ ...prev, [id]: false }));
    setResolvingIssueId((prev) => ({ ...prev, [id]: undefined }));
  };

  const handleClearAll = () => {
    resetAllState();
    setFiles(EMPTY_FILES);
    setExtraFiles([]);
    setAudience(null);
    setBrief(EMPTY_BRIEF);
    setSwpConfig(EMPTY_SWP_CONFIG);
    setSwpTrips(null);
    setTripEdits({});
    setTripData({ ready: true, loaded: 0, total: 0, error: null });
    setUploadedSessionIds({});
    setUploadedBriefSignature(null);
    setPlannerSessionId(null);
    setAuditReports({});
    setAuditErrors({});
    setAuditLoading({});
    setResolvingIssueId({});
    setReuploadingSensiwatch(false);
    setReuploadError(null);
  };

  const handleResolveIssue = async (
    id: UploadSlotId,
    issueId: string,
    decisionId: string,
    selectedItems?: string[]
  ) => {
    const report = auditReports[id];
    if (!report) return;
    setResolvingIssueId((prev) => ({ ...prev, [id]: issueId }));
    try {
      const updated = await resolveIssue(report.session_id, issueId, decisionId, selectedItems);
      if (sessionIdsRef.current[id] !== report.session_id) return;
      // The audited data changed, so anything built on it is out of date.
      resetDownstreamState();
      setAuditReports((prev) => ({ ...prev, [id]: updated }));
    } catch (err) {
      setAuditErrors((prev) => ({
        ...prev,
        [id]: err instanceof AuditApiError ? err.message : "Could not apply that decision.",
      }));
    } finally {
      setResolvingIssueId((prev) => ({ ...prev, [id]: undefined }));
    }
  };

  // A corrected file re-uploaded from the SensiWatch outlier-correction step
  // (see AuditPage / OutlierCorrectionStep) -- uploaded into the SAME session, with
  // the audit state cleared so the pipeline re-runs from scratch on the corrected data.
  // Resolves to the (unchanged) session id, or null if the upload failed.
  const handleReuploadSensiwatch = async (file: File): Promise<string | null> => {
    const sessionId = sessionIdsRef.current.sensiwatch;
    if (!sessionId) return null;
    setReuploadingSensiwatch(true);
    setReuploadError(null);
    try {
      // Same session: the backend diffs the corrected file against the original upload and swaps the data in.
      await reuploadCorrected(sessionId, file);
      resetAllState();
      setFiles((prev) => ({ ...prev, sensiwatch: file }));
      setAuditReports((prev) => ({ ...prev, sensiwatch: undefined }));
      setAuditErrors((prev) => ({ ...prev, sensiwatch: undefined }));
      return sessionId;
    } catch (err) {
      setReuploadError(err instanceof AuditApiError ? err.message : "Could not upload the corrected file.");
      return null;
    } finally {
      setReuploadingSensiwatch(false);
    }
  };

  // A trip's times were changed on the Audit page: keep them in the Trips page's edit list too, so loading the
  // trips again keeps the change.
  const handleTripTimesEdited = (tripKey: string, result: SwpTimesResult) =>
    setTripEdits((prev) => ({
      ...prev,
      [tripKey]: {
        ...prev[tripKey],
        ...(result.departure_utc ? { departure: result.departure_utc } : {}),
        ...(result.arrival_utc ? { arrival: result.arrival_utc } : {}),
      },
    }));

  const handleRevertIssue = async (id: UploadSlotId, issueId: string) => {
    const report = auditReports[id];
    if (!report) return;
    setResolvingIssueId((prev) => ({ ...prev, [id]: issueId }));
    try {
      const updated = await revertIssue(report.session_id, issueId);
      if (sessionIdsRef.current[id] !== report.session_id) return;
      resetDownstreamState();
      setAuditReports((prev) => ({ ...prev, [id]: updated }));
    } catch (err) {
      setAuditErrors((prev) => ({
        ...prev,
        [id]: err instanceof AuditApiError ? err.message : "Could not revert that change.",
      }));
    } finally {
      setResolvingIssueId((prev) => ({ ...prev, [id]: undefined }));
    }
  };

  return (
    <BrowserRouter>
      <AirTooltipLayer />
      <DataSourceContext.Provider value={dataSource}>
      <TripDataContext.Provider value={tripData}>
      <PlannerSkippedContext.Provider value={plannerSkipped}>
      <ChatProvider
        brief={brief}
        onBriefChange={setBrief}
        files={files}
        sessionId={uploadedSessionIds.sensiwatch ?? null}
        auditReport={auditReports.sensiwatch}
      >
      <Routes>
        <Route path="/" element={<WelcomePage />} />
        <Route
          path="/upload"
          element={
            <UploadPage
              files={files}
              extraFiles={extraFiles}
              onExtraFilesChange={handleExtraFilesChange}
              audience={audience}
              onAudienceChange={setAudience}
              brief={brief}
              dataSource={dataSource}
              onSourceChange={handleSourceChange}
              config={swpConfig}
              onConfigChange={setSwpConfig}
              trips={swpTrips}
              onTripsChange={setSwpTrips}
              edits={tripEdits}
              onEditsChange={setTripEdits}
              onLoadComplete={handleLoadComplete}
              onSelect={handleSelect}
              onRemove={handleRemove}
              onClearAll={handleClearAll}
              onBriefChange={setBrief}
              onUploadComplete={handleUploadComplete}
              uploadedSessionIds={uploadedSessionIds}
              uploadedBriefSignature={uploadedBriefSignature}
            />
          }
        />
        <Route
          path="/planner"
          element={<PlannerPage sessionId={plannerSessionId} files={files} />}
        />
        <Route
          path="/audit"
          element={
            <AuditPage
              files={files}
              uploadedSessionIds={uploadedSessionIds}
              auditReports={auditReports}
              auditLoading={auditLoading}
              auditErrors={auditErrors}
              resolvingIssueId={resolvingIssueId}
              onRunAudit={handleRunAudit}
              onResolveIssue={handleResolveIssue}
              onRevertIssue={handleRevertIssue}
              onReuploadSensiwatch={handleReuploadSensiwatch}
              reuploadingSensiwatch={reuploadingSensiwatch}
              reuploadError={reuploadError}
              onTripTimesEdited={handleTripTimesEdited}
              programId={swpConfig.programId}
            />
          }
        />
        <Route path="/features" element={<FeaturesPage files={files} auditReports={auditReports} />} />
        <Route path="/analysis" element={<AnalysisPage files={files} auditReports={auditReports} />} />
        <Route path="/report" element={<ReportPage files={files} auditReports={auditReports} />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
      <ChatPanel />
      </ChatProvider>
      </PlannerSkippedContext.Provider>
      </TripDataContext.Provider>
      </DataSourceContext.Provider>
    </BrowserRouter>
  );
}

export default App;
