import { useEffect, useState } from "react";
import { api } from "./api";
import type { RawJobItem } from "./types";

const REASON_LABELS: Record<string, string> = {
  matched: "Matched (in Live Leads)",
  role_mismatch: "Not a target role",
  excluded_seniority: "Senior / intern / apprentice",
  not_a_job_role: "Not a job title",
  non_uk_location: "Outside the UK",
  recruiter_agency: "Recruitment agency",
  training_scheme: "Paid training scheme",
  unverified_hiring_lead: "Hiring lead · needs a vacancy link",
  unverified_employer_link: "Employer vacancy or UK location needs verification",
};

/** Every job any scan fetched — including the ones the filters rejected, and why. */
export default function RawJobsTab() {
  const [items, setItems] = useState<RawJobItem[]>([]);
  const [reasons, setReasons] = useState<Record<string, number>>({});
  const [total, setTotal] = useState(0);
  const [search, setSearch] = useState("");
  const [reason, setReason] = useState("all");

  useEffect(() => {
    const t = setTimeout(() => {
      api
        .listRawJobs({ search, reason, limit: 300 })
        .then((res) => {
          setItems(res.items);
          setReasons(res.reasons);
          setTotal(res.total);
        })
        .catch(() => undefined);
    }, 250);
    return () => clearTimeout(t);
  }, [search, reason]);

  const allCount = Object.values(reasons).reduce((a, b) => a + b, 0);

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-center gap-3 rounded-xl border border-slate-800 bg-[#111722] p-4">
        <input
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder={`Search all ${allCount.toLocaleString()} fetched jobs (title, company, location)...`}
          className="w-80 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
        />
        <select
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
        >
          <option value="all">All results ({allCount.toLocaleString()})</option>
          {Object.entries(reasons).map(([k, v]) => (
            <option key={k} value={k === "matched" ? "matched" : k}>
              {REASON_LABELS[k] || k} ({v.toLocaleString()})
            </option>
          ))}
        </select>
        <span className="text-xs text-slate-400">
          Showing {items.length} of {total.toLocaleString()}
        </span>
      </div>

      <div className="overflow-hidden rounded-xl border border-slate-800">
        <table className="w-full text-left text-xs">
          <thead className="bg-slate-900 text-slate-400">
            <tr>
              <th className="px-3 py-2">Title</th>
              <th className="px-3 py-2">Company</th>
              <th className="px-3 py-2">Location</th>
              <th className="px-3 py-2">Source</th>
              <th className="px-3 py-2">Filter result</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800">
            {items.map((j) => (
              <tr key={j.id} className="hover:bg-slate-900/60">
                <td className="px-3 py-2">
                  <a href={j.apply_url} target="_blank" rel="noreferrer" className="text-slate-100 hover:text-sky-300">
                    {j.title}
                  </a>
                  {j.lead_notes && <div className="mt-1 text-slate-400">{j.lead_notes}</div>}
                </td>
                <td className="px-3 py-2 text-slate-300">{j.company_name}</td>
                <td className="px-3 py-2 text-slate-400">{j.location}</td>
                <td className="px-3 py-2 text-slate-400">{j.source}</td>
                <td className={`px-3 py-2 ${j.reject_reason ? "text-slate-500" : "text-emerald-300"}`}>
                  {REASON_LABELS[j.reject_reason || "matched"] || j.reject_reason}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
