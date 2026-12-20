export interface HealthResponse {
  ok: boolean;
  scan_running: boolean;
  tasks_running?: {
    scan: boolean;
    discovery: boolean;
    llm_scoring: boolean;
  };
  next_daily_scan: string | null;
  ollama: {
    reachable: boolean;
    model: string;
    models: string[];
    cloud_model?: string;
    cloud_pool?: {
      total_keys: number;
      available_keys: number;
      exhausted_keys: number;
      dead_keys?: number;
      cycles_completed: number;
      key_states: Record<string, string>;
    };
    local_reachable?: boolean;
    local_model?: string;
    error?: string;
  };
  stats: {
    companies_total: number;
    companies_sponsors: number;
    companies_intl_sponsors?: Record<string, number>;
    companies_ats_ready: number;
    companies_pending_discovery: number;
    jobs_total: number;
    jobs_new_today: number;
    jobs_daily_target: number;
    jobs_uk_actionable: number;
    applications_total: number;
    applications_uk: number;
    last_scan_at: string;
    last_daily_scan_at?: string;
    last_gmail_sync_at: string;
    registry_built_at: string;
  };
  portal_platforms?: Record<string, number>;
  last_research_scan?: {
    run_id: number;
    finished_at: string;
    jobs_new: number;
    details: {
      vacancy_checks?: { checked?: number; states?: Record<string, number> };
      sponsor_research?: { queries?: number; boards_added?: number };
      structured_feeds?: { jobs_checked?: number; verified?: number; boards_added?: number; new_board_matches?: number };
    };
  } | null;
  last_scan_funnel?: {
    run_id: number;
    finished_at: string;
    jobs_fetched: number;
    jobs_matched: number;
    jobs_new: number;
    duplicates_merged: number;
    reject_reasons: Record<string, number>;
    feed_counts: Record<string, number>;
    new_boards_scanned?: number;
    vacancy_checks?: { checked?: number; states?: Record<string, number> };
    errors_count?: number;
  } | null;
}

export interface JobItem {
  id: number;
  dedup_key: string;
  company_name: string;
  title: string;
  role_cluster: string;
  location: string;
  apply_url: string;
  source: string;
  posted_at: string;
  discovered_at: string;
  is_uk_sponsor_company: number;
  sponsorship_signal: "explicit_yes" | "licensed_sponsor" | "unknown" | "explicit_no";
  assessment_warning: number;
  assessment_warning_text: string;
  grad_2027_fit: string;
  fit_score: number;
  recommended_resume: string;
  company_tier: "mid_market" | "big_tech";
  llm_summary: string;
  llm_watchouts: string;
  already_applied_match: number;
  status: string;
  description_preview: string;
  also_seen_on?: string;
  apply_platform?: string;
  vacancy_state?: string;
  vacancy_evidence?: string;
  work_authorisation_evidence?: string;
}

export interface ApplicationItem {
  id: number;
  company_name: string;
  role_title: string;
  location: string;
  country: string;
  apply_url: string;
  source: string;
  status: string;
  resume_used: string;
  applied_at: string;
  last_email_at: string;
  gmail_link: string;
  notes: string;
}

export interface CompanyItem {
  id: number;
  company_number: string;
  name: string;
  city: string;
  postcode: string;
  sic_codes: string;
  domain: string;
  careers_url: string;
  ats_type: string;
  is_uk_sponsor: number;
  priority_tier: number;
  discover_status: string;
  active_job_count: number;
  last_scraped_at: string | null;
}

export interface ScrapeRunItem {
  id: number;
  run_type: string;
  status: string;
  started_at: string;
  finished_at: string;
  companies_checked: number;
  jobs_fetched: number;
  jobs_prefiltered: number;
  jobs_new: number;
  jobs_llm_scored: number;
  errors_count: number;
  details_json: string;
}

export interface RawJobItem {
  id: number;
  company_name: string;
  title: string;
  location: string;
  apply_url: string;
  source: string;
  posted_at: string;
  reject_reason: string;
  lead_notes: string;
  first_seen_at: string;
  last_seen_at: string;
}
