import type {
  ApplicationItem,
  CompanyItem,
  HealthResponse,
  JobItem,
  RawJobItem,
  ScrapeRunItem,
} from "./types";

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
    ...init,
  });
  if (!res.ok) {
    throw new Error(`API ${res.status}: ${await res.text()}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: () => req<HealthResponse>("/api/health"),

  listJobs: (params: Record<string, string | number | boolean>) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => qs.set(k, String(v)));
    return req<{ items: JobItem[]; portal_counts: { workday: number; other: number } }>(`/api/jobs?${qs.toString()}`);
  },

  updateJob: (id: number, body: { status?: string; resume_used?: string; notes?: string }) =>
    req<{ ok: boolean }>(`/api/jobs/${id}`, { method: "PATCH", body: JSON.stringify(body) }),

  listApplications: (params: Record<string, string>) => {
    const qs = new URLSearchParams(params);
    return req<{ items: ApplicationItem[]; breakdown: Record<string, number> }>(
      `/api/applications?${qs.toString()}`
    );
  },

  createApplication: (body: {
    company_name: string;
    role_title: string;
    location: string;
    country: string;
    apply_url: string;
    status: string;
    resume_used: string;
    notes: string;
  }) => req<{ ok: boolean; id: number }>("/api/applications", { method: "POST", body: JSON.stringify(body) }),

  updateApplication: (id: number, body: { status?: string; resume_used?: string; notes?: string }) =>
    req<{ ok: boolean }>(`/api/applications/${id}`, { method: "PATCH", body: JSON.stringify(body) }),

  listCompanies: (params: Record<string, string | number | boolean>) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => qs.set(k, String(v)));
    return req<{ items: CompanyItem[]; ats_breakdown: Record<string, number> }>(
      `/api/companies?${qs.toString()}`
    );
  },

  listRuns: () => req<{ items: ScrapeRunItem[] }>("/api/runs"),

  triggerScan: (discovery_batch = 200, max_llm_jobs = 45) =>
    req<{ ok: boolean; message: string }>("/api/runs/scan", {
      method: "POST",
      body: JSON.stringify({ discovery_batch, max_llm_jobs }),
    }),

  listRawJobs: (params: Record<string, string | number>) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => qs.set(k, String(v)));
    return req<{ total: number; reasons: Record<string, number>; items: RawJobItem[] }>(`/api/raw_jobs?${qs.toString()}`);
  },

  findPortals: (batch_size = 2000) =>
    req<{ ok: boolean; message: string }>(`/api/runs/find-portals?batch_size=${batch_size}`, { method: "POST" }),

  triggerDiscovery: (batch_size = 1000) =>
    req<{ ok: boolean; message: string }>(`/api/runs/discover?batch_size=${batch_size}`, {
      method: "POST",
    }),

  triggerScore: (max_jobs = 30) =>
    req<{ ok: boolean; message: string }>(`/api/runs/score?max_jobs=${max_jobs}`, {
      method: "POST",
    }),

  syncGmail: (body: { gmail_address?: string; app_password?: string; since_imap?: string; import_logs_too?: boolean }) =>
    req<{ ok: boolean; log_import: Record<string, number>; gmail: Record<string, unknown>; total_applications: number }>(
      "/api/gmail/sync",
      { method: "POST", body: JSON.stringify(body) }
    ),
};
