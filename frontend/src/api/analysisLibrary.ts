// The team analysis library: analyses colleagues on the same program shared by putting them in a downloaded report.
// Mirrors backend/app/routers/analysis_library.py. The program is the one on the session, never sent from here.
import { API_BASE_URL, apiFetch, downloadFile } from "./apiFetch";
import { AuditApiError, type AnalysisRepositoryEntry } from "./audit";

export type FitStatus = "ok" | "creates_features" | "blocked";

/** One input of an analysis (a column or a feature) and where this data stands on it. */
export interface LibraryRequirement {
  kind: "column" | "feature";
  name: string;
  state: "ok" | "missing" | "creatable" | "blocked" | "clash";
  note: string;
  source: string;
}

export interface LibraryFit {
  status: FitStatus;
  requirements: LibraryRequirement[];
  missing_columns: string[];
  needs_features: string[];
  type_warnings: string[];
  reason: string;
}

export interface LibraryCard {
  key: string;
  owner_id: string;
  owner_name: string;
  is_mine: boolean;
  name: string;
  description: string;
  origin: "custom" | "ai_suggested" | "planner";
  chart_type: string | null;
  input_columns: string[];
  has_code: boolean;
  published_at: string;
  also_by: string[];
  already_added: boolean;
  already_added_as: string | null;
  similar_to: string[];
  name_clash: boolean;
  fit: LibraryFit;
}

export interface LibraryPerson {
  user_id: string;
  user_name: string;
  is_me: boolean;
  items: LibraryCard[];
}

export interface LibraryList {
  enabled: boolean;
  program_id: string;
  total: number;
  truncated: boolean;
  applicable: number;
  people: LibraryPerson[];
}

async function failure(response: Response): Promise<AuditApiError> {
  try {
    const body = await response.json();
    return new AuditApiError(typeof body.detail === "string" ? body.detail : response.statusText);
  } catch {
    return new AuditApiError(response.statusText);
  }
}

export async function fetchTeamAnalyses(sessionId: string, query = ""): Promise<LibraryList> {
  const params = new URLSearchParams();
  if (query.trim()) params.set("q", query.trim());
  const response = await apiFetch(`${API_BASE_URL}/api/analysis-library/${sessionId}?${params}`);
  if (!response.ok) throw await failure(response);
  return response.json();
}

export async function importTeamAnalysis(sessionId: string, ownerId: string, key: string): Promise<AnalysisRepositoryEntry> {
  const response = await apiFetch(`${API_BASE_URL}/api/analysis-library/${sessionId}/import`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ owner_id: ownerId, key }),
  });
  if (!response.ok) throw await failure(response);
  return response.json();
}

export async function unpublishTeamAnalysis(sessionId: string, key: string): Promise<void> {
  const response = await apiFetch(`${API_BASE_URL}/api/analysis-library/${sessionId}/${encodeURIComponent(key)}`, { method: "DELETE" });
  if (!response.ok) throw await failure(response);
}

// ---- reports --------------------------------------------------------------------------------------------------
export interface ReportCard {
  report_id: string;
  owner_id: string;
  owner_name: string;
  is_mine: boolean;
  name: string;
  created_at: string;
  updated_at: string;
  analysis_keys: string[];
  slide_count: number;
  has_file: boolean;
  has_snapshot: boolean;
}

export interface ReportList {
  enabled: boolean;
  program_id: string;
  people: { user_id: string; user_name: string; is_me: boolean; count: number }[];
  reports: ReportCard[];
}

export interface ReportDetail {
  report: ReportCard;
  items: LibraryCard[];
}

export interface ReportSlide {
  id: string;
  name: string;
  description?: string;
  subtitle?: string;
  chart_type: string | null;
  chart_spec: { data: unknown[]; layout: Record<string, unknown> } | null;
  result_table?: Record<string, unknown>[];
  interpretation?: string;
  edit_heading?: string;
  edit_explanation?: string;
  edit_caption?: string;
}

export interface BulkImportResult {
  added: { key: string; name: string; entry_id: string }[];
  skipped: { key: string; name: string; reason: string }[];
}

const base = (sessionId: string) => `${API_BASE_URL}/api/analysis-library/${sessionId}`;

export async function fetchTeamReports(sessionId: string, user = ""): Promise<ReportList> {
  const params = new URLSearchParams();
  if (user) params.set("user", user);
  const response = await apiFetch(`${base(sessionId)}/reports?${params}`);
  if (!response.ok) throw await failure(response);
  return response.json();
}

export async function fetchTeamReportDetail(sessionId: string, ownerId: string, reportId: string): Promise<ReportDetail> {
  const response = await apiFetch(`${base(sessionId)}/reports/${encodeURIComponent(ownerId)}/${reportId}`);
  if (!response.ok) throw await failure(response);
  return response.json();
}

export async function fetchTeamReportSlides(sessionId: string, ownerId: string, reportId: string): Promise<ReportSlide[]> {
  const response = await apiFetch(`${base(sessionId)}/reports/${encodeURIComponent(ownerId)}/${reportId}/view`);
  if (!response.ok) throw await failure(response);
  return (await response.json()).slides;
}

export function downloadTeamReport(sessionId: string, report: ReportCard): Promise<void> {
  return downloadFile(`/api/analysis-library/${sessionId}/reports/${encodeURIComponent(report.owner_id)}/${report.report_id}/download`, `${report.name}.pptx`);
}

export async function importTeamReport(sessionId: string, ownerId: string, reportId: string): Promise<BulkImportResult> {
  const response = await apiFetch(`${base(sessionId)}/reports/${encodeURIComponent(ownerId)}/${reportId}/import`, { method: "POST" });
  if (!response.ok) throw await failure(response);
  return response.json();
}

export async function unpublishTeamReport(sessionId: string, reportId: string): Promise<void> {
  const response = await apiFetch(`${base(sessionId)}/reports/${reportId}`, { method: "DELETE" });
  if (!response.ok) throw await failure(response);
}
