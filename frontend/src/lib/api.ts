import type {
  HealthStatus,
  IncidentStage,
  IncidentState,
  LineageGraph,
  MetricSnapshot,
} from "./types";

/**
 * Typed client for the BlackBox backend API.
 * Base URL comes from NEXT_PUBLIC_BLACKBOX_API_URL (default http://localhost:8400).
 */

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_BLACKBOX_API_URL ?? "http://localhost:8400";

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status?: number,
    public readonly url?: string,
    public readonly partialReset = false,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const url = `${API_BASE_URL}${path}`;
  let res: Response;
  try {
    res = await fetch(url, {
      cache: "no-store",
      ...init,
      headers: {
        "Content-Type": "application/json",
        ...init?.headers,
      },
    });
  } catch (err) {
    throw new ApiError(
      `Backend unreachable: ${err instanceof Error ? err.message : String(err)}`,
      undefined,
      url,
    );
  }
  if (!res.ok) {
    const problem = await res.json().catch(() => null);
    const message = typeof problem?.detail === "string"
      ? problem.detail
      : `Request failed with HTTP ${res.status}`;
    throw new ApiError(message, res.status, url, res.headers.get("X-BlackBox-Reset") === "partial");
  }
  return (await res.json()) as T;
}

export function getHealth(): Promise<HealthStatus> {
  return fetchJson("/api/health");
}

export function getMetricsSnapshot(): Promise<MetricSnapshot> {
  return fetchJson("/api/metrics/snapshot");
}

export function getLineageGraph(): Promise<LineageGraph> {
  return fetchJson("/api/lineage/graph");
}

export function createIncident(
  report_text: string,
  token: string,
): Promise<{ incident_id: string }> {
  return post("/api/incidents", token, { report_text });
}

function post<T>(path: string, token: string, body?: object): Promise<T> {
  return fetchJson(path, {
    method: "POST",
    headers: { Authorization: `Bearer ${token}` },
    redirect: "error",
    body: body ? JSON.stringify(body) : undefined,
  });
}

export function getIncident(id: string): Promise<IncidentState> {
  return fetchJson(`/api/incidents/${encodeURIComponent(id)}`);
}

export interface IncidentListItem {
  id: string;
  stage: IncidentStage;
  resumable: boolean;
  report_text: string;
  created_at: string;
}

/** Newest-first list of incidents (used to resume an in-flight one on load). */
export function listIncidents(): Promise<IncidentListItem[]> {
  return fetchJson("/api/incidents");
}

/** URL for the SSE stream of incident state snapshots (used by EventSource). */
export function incidentEventsUrl(id: string): string {
  return `${API_BASE_URL}/api/incidents/${encodeURIComponent(id)}/events`;
}

export function repairIncident(id: string, token: string): Promise<{ ok: boolean }> {
  return post(`/api/incidents/${encodeURIComponent(id)}/repair`, token);
}

export function decideRepair(
  id: string, fingerprint: string, approve: boolean, token: string,
): Promise<{ ok: boolean }> {
  return post(`/api/incidents/${encodeURIComponent(id)}/decision`, token, { fingerprint, approve });
}

/** Rebuilds the broken fixture — takes ~15-30s on the backend. */
export function resetDemo(token: string): Promise<{ ok: boolean; steps: string[] }> {
  return post("/api/demo/reset", token);
}
