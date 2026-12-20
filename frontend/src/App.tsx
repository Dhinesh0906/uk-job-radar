import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ArrowsClockwise,
  Briefcase,
  Buildings,
  CheckCircle,
  EnvelopeSimple,
  GlobeHemisphereWest,
  Lightning,
  MagnifyingGlass,
  Plus,
  Robot,
  ShieldCheck,
  Trash,
  Warning,
} from "@phosphor-icons/react";
import { api } from "./api";
import RawJobsTab from "./RawJobsTab";
import AutoApplyTab from "./AutoApplyTab";
import SiteCrawlerTab from "./SiteCrawlerTab";
import RecruitersTab from "./RecruitersTab";
import type {
  ApplicationItem,
  CompanyItem,
  HealthResponse,
  JobItem,
  ScrapeRunItem,
} from "./types";

type Tab = "workday" | "other" | "auto_apply" | "crawler" | "recruiters" | "all_jobs" | "applications" | "companies" | "automation";

const CLUSTER_LABELS: Record<string, string> = {
  all: "All Role Clusters",
  software_backend: "Software & Backend",
  ai_ml: "AI & ML",
  data_ds: "Data & Analytics",
  graduate_programmes: "Graduate Programmes",
};

const APP_STATUSES = [
  "applied",
  "acknowledged",
  "oa_pending",
  "interview",
  "offer",
  "rejected",
  "withdrawn",
  "saved",
];

function SponsorBadge({ signal, isSponsor }: { signal: string; isSponsor: number }) {
  if (signal === "explicit_no") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full border border-rose-500/30 bg-rose-500/10 px-2.5 py-0.5 text-xs font-medium text-rose-300">
        No Sponsorship
      </span>
    );
  }
  if (signal === "explicit_yes") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full border border-emerald-400/40 bg-emerald-500/15 px-2.5 py-0.5 text-xs font-medium text-emerald-300">
        <ShieldCheck size={13} weight="bold" /> Explicit Visa Sponsorship
      </span>
    );
  }
  if (isSponsor || signal === "licensed_sponsor") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full border border-sky-400/30 bg-sky-500/10 px-2.5 py-0.5 text-xs font-medium text-sky-300">
        <ShieldCheck size={13} /> UK Sponsor Licence
      </span>
    );
  }
  return (
    <span className="inline-flex items-center rounded-full border border-slate-700 bg-slate-800/70 px-2.5 py-0.5 text-xs text-slate-400">
      Sponsorship Unconfirmed
    </span>
  );
}

function StatusPill({ status }: { status: string }) {
  const styles: Record<string, string> = {
    offer: "border-emerald-500/40 bg-emerald-500/15 text-emerald-300",
    interview: "border-emerald-400/30 bg-emerald-500/10 text-emerald-300",
    oa_pending: "border-amber-400/40 bg-amber-500/15 text-amber-300",
    acknowledged: "border-sky-400/30 bg-sky-500/10 text-sky-300",
    applied: "border-indigo-400/30 bg-indigo-500/10 text-indigo-300",
    rejected: "border-rose-500/30 bg-rose-500/10 text-rose-300",
    withdrawn: "border-slate-600 bg-slate-800 text-slate-400",
    saved: "border-slate-600 bg-slate-800 text-slate-300",
  };
  return (
    <span
      className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium capitalize ${
        styles[status] || styles.saved
      }`}
    >
      {status.replace("_", " ")}
    </span>
  );
}

export default function App() {
  const [tab, setTab] = useState<Tab>("other");
  const [portalCounts, setPortalCounts] = useState({ workday: 0, other: 0 });
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [jobs, setJobs] = useState<JobItem[]>([]);
  const [apps, setApps] = useState<ApplicationItem[]>([]);
  const [appBreakdown, setAppBreakdown] = useState<Record<string, number>>({});
  const [companies, setCompanies] = useState<CompanyItem[]>([]);
  const [atsBreakdown, setAtsBreakdown] = useState<Record<string, number>>({});
  const [runs, setRuns] = useState<ScrapeRunItem[]>([]);
  const [banner, setBanner] = useState<string>("");

  // Job filters
  const [cluster, setCluster] = useState("all");
  const [sourceFilter, setSourceFilter] = useState("all");
  const [tierFilter, setTierFilter] = useState("mid_market");
  const [sponsorOnly, setSponsorOnly] = useState(false);
  const [hideApplied, setHideApplied] = useState(true);
  const [hideNoSponsor, setHideNoSponsor] = useState(true);
  const [assessmentOnly, setAssessmentOnly] = useState(false);
  const [jobSearch, setJobSearch] = useState("");

  // Applications filters + quick add
  const [appStatus, setAppStatus] = useState("all");
  const [appCountry, setAppCountry] = useState("all");
  const [appSearch, setAppSearch] = useState("");
  const [showAddApp, setShowAddApp] = useState(false);
  const [newApp, setNewApp] = useState({
    company_name: "",
    role_title: "",
    location: "London, UK",
    country: "UK",
    apply_url: "",
    status: "applied",
    resume_used: "Applied AI",
    notes: "",
  });

  // Companies filters
  const [compSearch, setCompSearch] = useState("");
  const [compSponsorOnly, setCompSponsorOnly] = useState(true);
  const [compAtsFilter, setCompAtsFilter] = useState("all");

  // Gmail form
  const [gmailEmail, setGmailEmail] = useState("");  // empty = the server uses GMAIL_ADDRESS from .env
  const [gmailPass, setGmailPass] = useState("");

  const refreshHealth = useCallback(async () => {
    const h = await api.health();
    setHealth(h);
  }, []);

  const refreshJobs = useCallback(async () => {
    const res = await api.listJobs({
      portal: tab === "workday" ? "workday" : "other",
      cluster,
      source: sourceFilter,
      tier: tierFilter,
      status: "active",
      sponsor_only: sponsorOnly,
      hide_applied: hideApplied,
      hide_no_sponsor: hideNoSponsor,
      assessment_only: assessmentOnly,
      search: jobSearch,
      limit: 250,
    });
    setJobs(res.items);
    setPortalCounts(res.portal_counts);
  }, [tab, cluster, sourceFilter, tierFilter, sponsorOnly, hideApplied, hideNoSponsor, assessmentOnly, jobSearch]);

  const refreshApps = useCallback(async () => {
    const res = await api.listApplications({
      status: appStatus,
      country: appCountry,
      search: appSearch,
    });
    setApps(res.items);
    setAppBreakdown(res.breakdown);
  }, [appStatus, appCountry, appSearch]);

  const refreshCompanies = useCallback(async () => {
    const res = await api.listCompanies({
      sponsor_only: compSponsorOnly,
      ats_type: compAtsFilter,
      search: compSearch,
      limit: 120,
    });
    setCompanies(res.items);
    setAtsBreakdown(res.ats_breakdown);
  }, [compSponsorOnly, compAtsFilter, compSearch]);

  const refreshRuns = useCallback(async () => {
    const res = await api.listRuns();
    setRuns(res.items);
  }, []);

  useEffect(() => {
    void refreshHealth();
    void refreshJobs();
    void refreshApps();
    void refreshCompanies();
    void refreshRuns();
  }, [refreshHealth, refreshJobs, refreshApps, refreshCompanies, refreshRuns]);

  useEffect(() => {
    if (!health?.scan_running) return;
    const t = setInterval(() => {
      void refreshHealth();
      void refreshJobs();
      void refreshCompanies();
      void refreshRuns();
    }, 3500);
    return () => clearInterval(t);
  }, [health?.scan_running, refreshHealth, refreshJobs, refreshCompanies, refreshRuns]);

  const handleJobAction = async (job: JobItem, status: string) => {
    try {
      // Optimistically remove acted-on item from active queue immediately
      setJobs((prev) => prev.filter((j) => j.id !== job.id));
      await api.updateJob(job.id, { status, resume_used: job.recommended_resume || "Applied AI" });
      setBanner(`Marked "${job.title}" @ ${job.company_name} as ${status}.`);
      await Promise.all([refreshApps(), refreshHealth()]);
    } catch (err) {
      setBanner(`Action failed: ${err instanceof Error ? err.message : String(err)}`);
      await refreshJobs();
    }
  };

  const handleTriggerScan = async () => {
    try {
      const res = await api.triggerScan(2000, 30);
      setBanner(res.message);
      await refreshHealth();
    } catch (err) {
      setBanner(`Scan error: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleDiscoverBatch = async () => {
    try {
      const res = await api.triggerDiscovery(1000);
      setBanner(res.message);
      await refreshHealth();
    } catch (err) {
      setBanner(`Discovery error: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleScoreBatch = async () => {
    try {
      const res = await api.triggerScore(30);
      setBanner(res.message);
      await refreshHealth();
    } catch (err) {
      setBanner(`AI score error: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleGmailSync = async () => {
    try {
      const res = await api.syncGmail({
        gmail_address: gmailEmail,
        app_password: gmailPass || undefined,
        since_imap: "20-Oct-2026",
        import_logs_too: true,
      });
      const g = res.gmail as { ok?: boolean; error?: string; imported?: number; scanned?: number };
      if (g.ok) {
        setBanner(`Synced Gmail (${g.scanned ?? 0} messages checked, ${g.imported ?? 0} updates). Total tracked: ${res.total_applications}.`);
      } else {
        setBanner(`Imported ${res.log_import?.processed ?? 0} log entries (${res.total_applications} total). Live IMAP note: ${g.error || "credentials needed"}`);
      }
      await Promise.all([refreshApps(), refreshHealth()]);
    } catch (err) {
      setBanner(`Sync error: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleCreateApp = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newApp.company_name.trim() || !newApp.role_title.trim()) return;
    await api.createApplication(newApp);
    setShowAddApp(false);
    setNewApp({ ...newApp, company_name: "", role_title: "", apply_url: "", notes: "" });
    setBanner(`Logged application for ${newApp.company_name}.`);
    await Promise.all([refreshApps(), refreshJobs(), refreshHealth()]);
  };

  const atsTotal = useMemo(
    () =>
      Object.entries(atsBreakdown)
        // "custom" pages are plain company websites, not job portals with a listing API
        .filter(([k]) => k !== "unknown" && k !== "custom")
        .reduce((sum, [, v]) => sum + v, 0),
    [atsBreakdown]
  );

  return (
    <div className="min-h-screen bg-[#090d14] text-slate-100">
      {/* Header */}
      <header className="sticky top-0 z-20 border-b border-slate-800/80 bg-[#090d14]/90 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 px-5 py-3.5">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg border border-emerald-500/30 bg-emerald-500/10 text-emerald-400">
              <GlobeHemisphereWest size={20} weight="duotone" />
            </div>
            <div>
              <h1 className="text-base font-semibold tracking-tight text-white">UK Job Radar</h1>
              <p className="text-xs text-slate-400">
                Offline SQLite + FastAPI • May 2027 Grad • Local Ollama ({health?.ollama.model || "gemma4"})
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium ${
                health?.ollama.reachable
                  ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
                  : "border-amber-500/30 bg-amber-500/10 text-amber-300"
              }`}
              title={`Cloud pool: ${health?.ollama.cloud_pool?.total_keys ?? 0} keys | Local reachable: ${String(health?.ollama.local_reachable ?? false)}`}
            >
              <Robot size={14} />
              {health?.ollama.cloud_pool?.total_keys
                ? `${health.ollama.cloud_model || "gemma4:31b-cloud"} (${health.ollama.cloud_pool.total_keys} keys)`
                : health?.ollama.local_reachable
                  ? `Local ${health.ollama.local_model}`
                  : "Heuristic Mode"}
            </span>
            <button
              onClick={handleScoreBatch}
              disabled={Boolean(health?.tasks_running?.llm_scoring)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-sky-500/40 bg-sky-500/15 px-3 py-1.5 text-xs font-semibold text-sky-200 transition hover:bg-sky-500/25 disabled:opacity-50"
            >
              <Robot size={14} />
              {health?.tasks_running?.llm_scoring ? "Scoring AI..." : "Score AI"}
            </button>
            <button
              onClick={handleTriggerScan}
              disabled={Boolean(health?.tasks_running?.scan)}
              className="inline-flex items-center gap-2 rounded-lg bg-emerald-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 transition hover:bg-emerald-400 disabled:opacity-50"
            >
              <ArrowsClockwise size={15} className={health?.tasks_running?.scan ? "animate-spin" : ""} />
              {health?.tasks_running?.scan ? "Scanning + discovering..." : "Scan + Discover"}
            </button>
          </div>
        </div>

        {/* KPI Bar + Navigation */}
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 border-t border-slate-800/70 px-5 py-2.5 text-xs">
          <nav className="flex items-center gap-1.5">
            {[
              { id: "other" as Tab, label: `Other Portals (${portalCounts.other})`, icon: Lightning },
              { id: "workday" as Tab, label: `Workday (${portalCounts.workday})`, icon: Buildings },
              { id: "auto_apply" as Tab, label: "Auto Apply", icon: Robot },
              { id: "crawler" as Tab, label: "Website Crawler", icon: GlobeHemisphereWest },
              { id: "recruiters" as Tab, label: "Recruiter Emails", icon: EnvelopeSimple },
              { id: "all_jobs" as Tab, label: "All Fetched Jobs", icon: MagnifyingGlass },
              { id: "applications" as Tab, label: `My Applications (${health?.stats.applications_total ?? apps.length})`, icon: Briefcase },
              { id: "companies" as Tab, label: `UK Companies (${health?.stats.companies_total.toLocaleString() ?? "0"})`, icon: Buildings },
              { id: "automation" as Tab, label: "Gmail & Scheduler", icon: EnvelopeSimple },
            ].map((item) => {
              const Icon = item.icon;
              const active = tab === item.id;
              return (
                <button
                  key={item.id}
                  onClick={() => setTab(item.id)}
                  className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 font-medium transition ${
                    active
                      ? "bg-slate-800 text-white shadow-sm ring-1 ring-slate-700"
                      : "text-slate-400 hover:bg-slate-800/50 hover:text-slate-200"
                  }`}
                >
                  <Icon size={15} />
                  {item.label}
                </button>
              );
            })}
          </nav>

          <div className="flex flex-wrap items-center gap-4 text-slate-400">
            <span title="Official sponsor lists: GOV.UK register, IND (Netherlands), Irish employment permits, Canada LMIA (tech)">
              Sponsors: UK <strong className="text-sky-300">{health?.stats.companies_sponsors.toLocaleString() ?? 0}</strong>
              {Object.entries(health?.stats.companies_intl_sponsors ?? {}).map(([code, n]) => (
                <span key={code}> · {code} <strong className="text-sky-300">{n.toLocaleString()}</strong></span>
              ))}
            </span>
            <span>
              Job Portals Scanned: <strong className="text-emerald-300">{atsTotal.toLocaleString()}</strong>
            </span>
            <span title="Distinct matching vacancies first added since midnight UK time">
              New today <strong className="text-sky-300">{health?.stats.jobs_new_today ?? 0} / {health?.stats.jobs_daily_target ?? 50}</strong>
            </span>
            <span>
              Jobs in database <strong className="text-slate-200">{health?.stats.jobs_total.toLocaleString() ?? 0}</strong>
            </span>
            {health?.last_scan_funnel && (
              <span title={[
                ...Object.entries(health.last_scan_funnel.reject_reasons).map(([k, v]) => `${k} · ${v}`),
                ...Object.entries(health.last_scan_funnel.feed_counts).filter(([, count]) => count < 0).map(([source]) => `${source} unavailable`),
              ].join("\n")}>
                Last Scan: <strong className="text-slate-200">{health.last_scan_funnel.jobs_fetched.toLocaleString()}</strong> fetched →{" "}
                <strong className="text-emerald-300">{health.last_scan_funnel.jobs_matched}</strong> matched ·{" "}
                <strong className="text-sky-300">{health.last_scan_funnel.jobs_new}</strong> new
                {Boolean(health.last_scan_funnel.new_boards_scanned) && ` · ${health.last_scan_funnel.new_boards_scanned} new boards scanned`}
                {Boolean(health.last_scan_funnel.vacancy_checks?.checked) && ` · ${health.last_scan_funnel.vacancy_checks?.checked} links checked`}
                {Boolean(health.last_scan_funnel.errors_count) && ` · ${health.last_scan_funnel.errors_count} errors`}
              </span>
            )}
            <span>
              UK Apps Sent: <strong className="text-white">{health?.stats.applications_uk ?? 0}</strong>
            </span>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-5 py-6">
        {banner && (
          <div className="mb-4 flex items-center justify-between rounded-lg border border-sky-500/30 bg-sky-500/10 px-4 py-2.5 text-xs text-sky-200">
            <span>{banner}</span>
            <button onClick={() => setBanner("")} className="text-sky-300 hover:text-white">
              Dismiss
            </button>
          </div>
        )}

        {/* TAB 1: UK LIVE LEADS */}
        {tab === "auto_apply" && <AutoApplyTab onOpenTab={setTab} />}

        {(tab === "workday" || tab === "other") && (
          <section className="space-y-4">
            <div className="grid grid-cols-1 gap-3 rounded-xl border border-slate-800 bg-[#111722] p-4 md:grid-cols-12">
              <div className="relative md:col-span-4">
                <MagnifyingGlass size={15} className="absolute left-3 top-2.5 text-slate-500" />
                <input
                  value={jobSearch}
                  onChange={(e) => setJobSearch(e.target.value)}
                  placeholder="Search role, company, or UK city..."
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 py-2 pl-9 pr-3 text-xs text-slate-100 placeholder:text-slate-500 focus:border-emerald-500 focus:outline-none"
                />
              </div>
              <select
                value={cluster}
                onChange={(e) => setCluster(e.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs text-slate-200 md:col-span-3"
              >
                {Object.entries(CLUSTER_LABELS).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
              <select
                value={sourceFilter}
                onChange={(e) => setSourceFilter(e.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs text-slate-200 md:col-span-2"
              >
                <option value="all">All Portals</option>
                <option value="workday">Workday</option>
                <option value="greenhouse">Greenhouse</option>
                <option value="lever">Lever</option>
                <option value="ashby">Ashby</option>
                <option value="smartrecruiters">SmartRecruiters</option>
                <option value="workable">Workable</option>
                <option value="teamtailor">Teamtailor</option>
                <option value="bamboohr">BambooHR</option>
                <option value="pinpoint">Pinpoint</option>
                <option value="recruitee">Recruitee</option>
                <option value="personio">Personio</option>
                <option value="breezy">Breezy</option>
                <option value="rippling">Rippling</option>
                <option value="gradcracker">Gradcracker</option>
                <option value="brightnetwork">Bright Network</option>
                <option value="adzuna_uk">Adzuna UK</option>
                <option value="jooble">Jooble</option>
                <option value="reed_uk">Reed UK</option>
                <option value="arbeitnow">Arbeitnow</option>
                <option value="github_uk_2027">GitHub 2027</option>
                <option value="company_site">Company Site</option>
              </select>
              <select
                value={tierFilter}
                onChange={(e) => setTierFilter(e.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs text-slate-200 md:col-span-3"
              >
                <option value="mid_market">Mid-Market & Realistic (Recommended)</option>
                <option value="all">All Companies (Mid + Big Tech)</option>
                <option value="big_tech">Big Tech / Hyper-Selective Only</option>
              </select>
              <div className="flex flex-wrap items-center gap-3 text-xs text-slate-300 md:col-span-12">
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input type="checkbox" checked={sponsorOnly} onChange={(e) => setSponsorOnly(e.target.checked)} className="accent-emerald-500" />
                  Sponsor Only
                </label>
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input type="checkbox" checked={hideApplied} onChange={(e) => setHideApplied(e.target.checked)} className="accent-emerald-500" />
                  Hide Applied
                </label>
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input type="checkbox" checked={hideNoSponsor} onChange={(e) => setHideNoSponsor(e.target.checked)} className="accent-emerald-500" />
                  Hide Explicit No
                </label>
                <label className="inline-flex cursor-pointer items-center gap-1.5">
                  <input type="checkbox" checked={assessmentOnly} onChange={(e) => setAssessmentOnly(e.target.checked)} className="accent-amber-500" />
                  Assessment Warnings
                </label>
              </div>
            </div>

            {jobs.length === 0 ? (
              <div className="rounded-xl border border-dashed border-slate-800 bg-[#111722] p-10 text-center">
                <p className="text-sm font-medium text-slate-200">No matching UK openings loaded for these filters yet.</p>
                <p className="mt-1 text-xs text-slate-400">
                  Click <strong>Run UK Scan Now</strong> in the top bar to scan Workday, Greenhouse, Lever, Ashby, SmartRecruiters, Adzuna UK, and UK grad lists.
                </p>
              </div>
            ) : (
              <div className="space-y-3">
                {jobs.map((job) => (
                  <article
                    key={job.id}
                    className="rounded-xl border border-slate-800/90 bg-[#111722] p-4 transition hover:border-slate-700"
                  >
                    <div className="flex flex-wrap items-start justify-between gap-4">
                      <div className="space-y-1.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="rounded-md bg-emerald-500/15 px-2 py-0.5 font-mono text-xs font-bold text-emerald-300">
                            {job.fit_score}
                          </span>
                          <h2 className="text-sm font-semibold text-white">{job.title}</h2>
                          <span className="text-xs text-slate-400">• {job.company_name}</span>
                        </div>
                        <div className="flex flex-wrap items-center gap-2 text-xs">
                          <span className="text-slate-400">{job.location || "United Kingdom"}</span>
                          <span className="rounded bg-slate-800 px-2 py-0.5 text-slate-300">{job.source}</span>
                          {job.apply_platform && job.apply_platform !== job.source && (
                            <span className="text-slate-500">
                              {job.apply_platform.startsWith("via_") ? `via ${job.apply_platform.slice(4)}` : `applies on ${job.apply_platform}`}
                            </span>
                          )}
                          {job.vacancy_state === "open" && (
                            <span className="text-emerald-300" title={job.vacancy_evidence}>UK vacancy verified</span>
                          )}
                          {job.also_seen_on && (
                            <span className="text-slate-500">also on {job.also_seen_on.split(",").join(", ")}</span>
                          )}
                          <span className="rounded bg-slate-800 px-2 py-0.5 text-slate-300">
                            {CLUSTER_LABELS[job.role_cluster] || job.role_cluster}
                          </span>
                          <span title={job.work_authorisation_evidence || undefined}>
                            <SponsorBadge signal={job.sponsorship_signal} isSponsor={job.is_uk_sponsor_company} />
                          </span>
                          <span className="rounded border border-indigo-500/30 bg-indigo-500/10 px-2 py-0.5 text-indigo-300">
                            Use {job.recommended_resume || "Backend"} CV
                          </span>
                          {job.already_applied_match === 1 && (
                            <span className="rounded border border-purple-400/30 bg-purple-500/10 px-2 py-0.5 text-purple-300">
                              Already Applied / Matched
                            </span>
                          )}
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-2">
                        <a
                          href={job.apply_url}
                          target="_blank"
                          rel="noreferrer"
                          className="rounded-lg bg-slate-100 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-white"
                        >
                          {job.apply_platform?.startsWith("via_") ? "View listing" : "Apply direct"}
                        </a>
                        <button
                          onClick={() => handleJobAction(job, "applied")}
                          className="inline-flex items-center gap-1 rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-2.5 py-1.5 text-xs font-medium text-emerald-300 hover:bg-emerald-500/25"
                        >
                          <CheckCircle size={14} /> Mark Applied
                        </button>
                        <button
                          onClick={() => handleJobAction(job, "ignored")}
                          className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/70 px-2.5 py-1.5 text-xs text-slate-400 hover:text-rose-300"
                        >
                          <Trash size={14} /> Ignore
                        </button>
                      </div>
                    </div>

                    {job.assessment_warning === 1 && (
                      <div className="mt-2.5 flex items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-1.5 text-xs text-amber-200">
                        <Warning size={15} weight="fill" className="shrink-0 text-amber-400" />
                        <span>{job.assessment_warning_text || "Mentions in-person / onsite assessment centre — confirm remote option."}</span>
                      </div>
                    )}

                    {(job.llm_summary || job.description_preview) && (
                      <p className="mt-2.5 text-xs leading-relaxed text-slate-400">
                        {job.llm_summary ? (
                          <>
                            <strong className="text-slate-200">AI Read:</strong> {job.llm_summary}{" "}
                            {job.llm_watchouts && <span className="text-amber-300/90">Watchout: {job.llm_watchouts}</span>}
                          </>
                        ) : (
                          job.description_preview
                        )}
                      </p>
                    )}
                  </article>
                ))}
              </div>
            )}
          </section>
        )}

        {/* TAB 2: APPLICATION TRACKER */}
        {tab === "crawler" && <SiteCrawlerTab />}
        {tab === "recruiters" && <RecruitersTab />}
        {tab === "all_jobs" && <RawJobsTab />}

        {tab === "applications" && (
          <section className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap gap-2">
                <button
                  onClick={() => setAppStatus("all")}
                  className={`rounded-full border px-3 py-1 text-xs ${
                    appStatus === "all" ? "border-slate-500 bg-slate-800 text-white" : "border-slate-800 text-slate-400"
                  }`}
                >
                  All ({Object.values(appBreakdown).reduce((a, b) => a + b, 0)})
                </button>
                {APP_STATUSES.map((st) => (
                  <button
                    key={st}
                    onClick={() => setAppStatus(st)}
                    className={`rounded-full border px-3 py-1 text-xs capitalize ${
                      appStatus === st ? "border-emerald-500/50 bg-emerald-500/15 text-emerald-300" : "border-slate-800 text-slate-400"
                    }`}
                  >
                    {st.replace("_", " ")} ({appBreakdown[st] || 0})
                  </button>
                ))}
              </div>

              <button
                onClick={() => setShowAddApp((v) => !v)}
                className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-emerald-400"
              >
                <Plus size={14} weight="bold" /> Log Application
              </button>
            </div>

            {showAddApp && (
              <form onSubmit={handleCreateApp} className="grid grid-cols-1 gap-3 rounded-xl border border-slate-700 bg-[#111722] p-4 md:grid-cols-4">
                <input
                  required
                  placeholder="Company name"
                  value={newApp.company_name}
                  onChange={(e) => setNewApp({ ...newApp, company_name: e.target.value })}
                  className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                />
                <input
                  required
                  placeholder="Role title"
                  value={newApp.role_title}
                  onChange={(e) => setNewApp({ ...newApp, role_title: e.target.value })}
                  className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                />
                <input
                  placeholder="Location"
                  value={newApp.location}
                  onChange={(e) => setNewApp({ ...newApp, location: e.target.value })}
                  className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                />
                <input
                  placeholder="Apply URL"
                  value={newApp.apply_url}
                  onChange={(e) => setNewApp({ ...newApp, apply_url: e.target.value })}
                  className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                />
                <select
                  value={newApp.resume_used}
                  onChange={(e) => setNewApp({ ...newApp, resume_used: e.target.value })}
                  className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                >
                  <option value="Applied AI">Applied AI CV</option>
                  <option value="Backend">Backend CV</option>
                </select>
                <input
                  placeholder="Notes"
                  value={newApp.notes}
                  onChange={(e) => setNewApp({ ...newApp, notes: e.target.value })}
                  className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs md:col-span-2"
                />
                <button type="submit" className="rounded-lg bg-emerald-500 px-3 py-2 text-xs font-semibold text-slate-950">
                  Save to Offline DB
                </button>
              </form>
            )}

            <div className="flex flex-wrap gap-3">
              <input
                value={appSearch}
                onChange={(e) => setAppSearch(e.target.value)}
                placeholder="Filter by company or role..."
                className="w-full max-w-sm rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
              />
              <select
                value={appCountry}
                onChange={(e) => setAppCountry(e.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
              >
                <option value="all">All Countries</option>
                <option value="UK">UK Only</option>
                <option value="Ireland">Ireland</option>
                <option value="Europe">Europe</option>
                <option value="Canada">Canada</option>
              </select>
            </div>

            <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#111722]">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-800 bg-slate-900/70 text-slate-400">
                  <tr>
                    <th className="px-4 py-3">Company</th>
                    <th className="px-4 py-3">Role</th>
                    <th className="px-4 py-3">Location</th>
                    <th className="px-4 py-3">Applied</th>
                    <th className="px-4 py-3">Status</th>
                    <th className="px-4 py-3">CV Used</th>
                    <th className="px-4 py-3">Notes / Links</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/70">
                  {apps.map((app) => (
                    <tr key={app.id} className="hover:bg-slate-800/30">
                      <td className="px-4 py-2.5 font-medium text-white">{app.company_name}</td>
                      <td className="px-4 py-2.5 text-slate-200">{app.role_title}</td>
                      <td className="px-4 py-2.5 text-slate-400">
                        {app.location || app.country}
                      </td>
                      <td className="px-4 py-2.5 font-mono text-slate-400">{app.applied_at}</td>
                      <td className="px-4 py-2.5">
                        <div className="flex items-center gap-2">
                          <StatusPill status={app.status} />
                          <select
                            value={app.status}
                            onChange={async (e) => {
                              await api.updateApplication(app.id, { status: e.target.value });
                              await refreshApps();
                            }}
                            className="rounded border border-slate-700 bg-slate-900 px-1.5 py-0.5 text-[11px] text-slate-300"
                          >
                            {APP_STATUSES.map((s) => (
                              <option key={s} value={s}>
                                {s}
                              </option>
                            ))}
                          </select>
                        </div>
                      </td>
                      <td className="px-4 py-2.5">
                        <select
                          value={app.resume_used || "Applied AI"}
                          onChange={async (e) => {
                            await api.updateApplication(app.id, { resume_used: e.target.value });
                            await refreshApps();
                          }}
                          className="rounded border border-slate-700 bg-slate-900 px-1.5 py-0.5 text-[11px] text-slate-300"
                        >
                          <option value="Applied AI">Applied AI</option>
                          <option value="Backend">Backend</option>
                          <option value="Other">Other</option>
                        </select>
                      </td>
                      <td className="max-w-xs truncate px-4 py-2.5 text-slate-400" title={app.notes}>
                        {app.apply_url && (
                          <a href={app.apply_url} target="_blank" rel="noreferrer" className="mr-2 text-sky-400 hover:underline">
                            Job
                          </a>
                        )}
                        {app.gmail_link && (
                          <a href={app.gmail_link} target="_blank" rel="noreferrer" className="mr-2 text-emerald-400 hover:underline">
                            Mail
                          </a>
                        )}
                        {app.notes}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        )}

        {/* TAB 3: 50K UK COMPANIES & PORTALS */}
        {tab === "companies" && (
          <section className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-[#111722] p-4">
              <div className="flex flex-wrap items-center gap-3">
                <input
                  value={compSearch}
                  onChange={(e) => setCompSearch(e.target.value)}
                  placeholder="Search 100,000+ UK tech companies..."
                  className="w-64 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                />
                <select
                  value={compAtsFilter}
                  onChange={(e) => setCompAtsFilter(e.target.value)}
                  className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                >
                  <option value="all">All ATS Types</option>
                  <option value="workday">Workday</option>
                  <option value="greenhouse">Greenhouse</option>
                  <option value="lever">Lever</option>
                  <option value="ashby">Ashby</option>
                  <option value="smartrecruiters">SmartRecruiters</option>
                  <option value="workable">Workable</option>
                  <option value="teamtailor">Teamtailor</option>
                  <option value="bamboohr">BambooHR</option>
                  <option value="pinpoint">Pinpoint</option>
                  <option value="recruitee">Recruitee</option>
                  <option value="personio">Personio</option>
                  <option value="breezy">Breezy</option>
                  <option value="rippling">Rippling</option>
                  <option value="custom">Custom Careers</option>
                  <option value="unknown">Pending Discovery</option>
                </select>
                <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-slate-300">
                  <input
                    type="checkbox"
                    checked={compSponsorOnly}
                    onChange={(e) => setCompSponsorOnly(e.target.checked)}
                    className="accent-sky-400"
                  />
                  UK Licensed Sponsors Only
                </label>
              </div>

              <button
                onClick={handleDiscoverBatch}
                disabled={Boolean(health?.scan_running)}
                className="rounded-lg border border-sky-400/40 bg-sky-500/15 px-3.5 py-2 text-xs font-semibold text-sky-200 hover:bg-sky-500/25 disabled:opacity-50"
              >
                Discover Next +1,000 UK Companies
              </button>
            </div>

            <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#111722]">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-800 bg-slate-900/70 text-slate-400">
                  <tr>
                    <th className="px-4 py-3">Company</th>
                    <th className="px-4 py-3">City</th>
                    <th className="px-4 py-3">Sponsor Licence</th>
                    <th className="px-4 py-3">ATS / Portal</th>
                    <th className="px-4 py-3">Status</th>
                    <th className="px-4 py-3">Active Jobs</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/70">
                  {companies.map((c) => (
                    <tr key={c.id} className="hover:bg-slate-800/30">
                      <td className="px-4 py-2.5 font-medium text-white">
                        {c.name}
                        {c.domain && (
                          <a href={c.careers_url || c.domain} target="_blank" rel="noreferrer" className="ml-2 text-sky-400 hover:underline">
                            Link
                          </a>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-slate-400">{c.city || "UK"}</td>
                      <td className="px-4 py-2.5">
                        {c.is_uk_sponsor ? (
                          <span className="text-sky-300">Skilled Worker</span>
                        ) : (
                          <span className="text-slate-500">Unlicensed / Unmatched</span>
                        )}
                      </td>
                      <td className="px-4 py-2.5 font-mono text-slate-300">{c.ats_type}</td>
                      <td className="px-4 py-2.5 text-slate-400">{c.discover_status}</td>
                      <td className="px-4 py-2.5 font-mono text-emerald-300">{c.active_job_count}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        )}

        {/* TAB 4: GMAIL SYNC & DAILY AUTOMATION */}
        {tab === "automation" && (
          <section className="grid grid-cols-1 gap-6 lg:grid-cols-2">
            <div className="space-y-4 rounded-xl border border-slate-800 bg-[#111722] p-5">
              <h2 className="text-sm font-semibold text-white">Gmail Reconciliation (Oct 20 → Today)</h2>
              <p className="text-xs leading-relaxed text-slate-400">
                Your <strong>{health?.stats.applications_total ?? 0}</strong> applications are imported from your local tracker logs (newest entry mid-November). Connect Gmail below to pull in everything since.
                To pull Dec 1 – today directly from Gmail, enter a fresh 16-character Google App Password (your June 2026 token/app password expired) and click Sync.
              </p>
              <div className="space-y-2.5">
                <input
                  value={gmailEmail}
                  onChange={(e) => setGmailEmail(e.target.value)}
                  placeholder="Gmail address"
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                />
                <input
                  type="password"
                  value={gmailPass}
                  onChange={(e) => setGmailPass(e.target.value)}
                  placeholder="16-char Google App Password (leave blank to re-import local logs only)"
                  className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
                />
                <button
                  onClick={handleGmailSync}
                  className="inline-flex items-center gap-2 rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400"
                >
                  <EnvelopeSimple size={15} weight="bold" /> Sync Applications Now
                </button>
              </div>
              <div className="border-t border-slate-800 pt-3 text-xs text-slate-400">
                Last Gmail/Log Sync: <span className="text-slate-200">{health?.stats.last_gmail_sync_at || "Just now"}</span>
              </div>
            </div>

            <div className="space-y-4 rounded-xl border border-slate-800 bg-[#111722] p-5">
              <h2 className="text-sm font-semibold text-white">Daily Scheduler & Local Ollama Engine</h2>
              <div className="grid grid-cols-2 gap-3 text-xs">
                <div className="rounded-lg border border-slate-800 bg-slate-900/60 p-3">
                  <div className="text-slate-400">Next Daily Auto-Scan</div>
                  <div className="mt-1 font-mono text-emerald-300">
                    {health?.next_daily_scan ? new Date(health.next_daily_scan).toLocaleString() : "08:30 IST daily"}
                  </div>
                </div>
                <div className="rounded-lg border border-slate-800 bg-slate-900/60 p-3">
                  <div className="text-slate-400">LLM Engine</div>
                  <div className="mt-1 font-mono text-slate-200">
                    {health?.ollama.cloud_model || "gemma4:31b-cloud"} ({health?.ollama.cloud_pool?.total_keys ?? 0} keys)
                  </div>
                  <div className="mt-0.5 text-[11px] text-slate-400">
                    Fallback: {health?.ollama.local_reachable ? `Local ${health.ollama.local_model}` : "Heuristic"}
                  </div>
                </div>
              </div>
              {health?.last_research_scan && (
                <div className="rounded-lg border border-slate-800 bg-slate-900/60 p-3 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-1">
                    <span className="font-medium text-slate-200">Last sponsor research</span>
                    <time dateTime={health.last_research_scan.finished_at} className="text-slate-400">
                      {new Date(health.last_research_scan.finished_at).toLocaleString()}
                    </time>
                  </div>
                  <div className="mt-1 text-slate-300">
                    {health.last_research_scan.details.sponsor_research?.queries ?? 0} searches ·{" "}
                    {health.last_research_scan.details.vacancy_checks?.checked ?? 0} saved links checked ·{" "}
                    {health.last_research_scan.details.vacancy_checks?.states?.resolved ?? 0} employer links recovered ·{" "}
                    {health.last_research_scan.jobs_new} new jobs
                  </div>
                  {health.last_research_scan.details.structured_feeds && (
                    <div className="mt-1 text-slate-300">
                      {health.last_research_scan.details.structured_feeds.jobs_checked ?? 0} feed vacancies checked ·{" "}
                      {health.last_research_scan.details.structured_feeds.verified ?? 0} verified ·{" "}
                      {health.last_research_scan.details.structured_feeds.boards_added ?? 0} employer boards added
                    </div>
                  )}
                </div>
              )}
              <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-400">Recent Scan Runs</h3>
              <div className="max-h-64 space-y-2 overflow-y-auto">
                {runs.map((r) => (
                  <div key={r.id} className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-900/50 px-3 py-2 text-xs">
                    <div>
                      <span className="font-medium text-white">{r.run_type}</span>{" "}
                      <span className="text-slate-400">({r.status})</span>
                    </div>
                    <div className="font-mono text-slate-300">
                      checked {r.companies_checked} • matched {r.jobs_prefiltered} • new {r.jobs_new} • AI {r.jobs_llm_scored}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </section>
        )}
      </main>
    </div>
  );
}
