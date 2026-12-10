// The team analysis library: analyses colleagues on the same program shared by putting them in a downloaded report.
// Mirrors backend/app/routers/analysis_library.py. The program is the one on the session, never sent from here.
import { API_BASE_URL, apiFetch } from "./apiFetch";
import { AuditApiError, type AnalysisRepositoryEntry } from "./audit";

export type FitStatus = "ok" | "needs_features" | "missing_columns";

export interface LibraryFit {
  status: FitStatus;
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
