import { useEffect, useState } from "react";
import { EnvelopeSimple, MagnifyingGlass } from "@phosphor-icons/react";

interface Contact {
  id: number;
  company_name: string;
  email: string;
  kind: "job_ad" | "careers_page" | "contact_page" | string;
  role_based: number; // 0 HR person, 1 team inbox (careers@ / hr@)
  contact_name: string;
  source_url: string;
  location: string;
  status: "new" | "drafted" | "sent" | "skip";
  job_title: string | null;
  job_url: string | null;
  applied_before: number;
  found_at: string;
}

interface Preview {
  what_they_do?: string;
  tech_company?: boolean;
  job_closed?: boolean;
  to: string;
  subject: string;
  body: string;
  attachments: string[];
}

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, { headers: { "Content-Type": "application/json" }, cache: "no-store", ...init });
  if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`);
  return res.json() as Promise<T>;
}

const INBOX: Record<number, [string, string]> = {
  0: ["HR person", "bg-emerald-500/15 text-emerald-300"],
  1: ["Team inbox", "bg-slate-700/60 text-slate-300"],
};
const KIND: Record<string, string> = { job_ad: "job ad", careers_page: "careers page", contact_page: "contact page", team_page: "team page" };
const STATUS: Record<string, string> = {
  new: "text-slate-300",
  drafted: "text-amber-300",
  sent: "text-emerald-300",
  skip: "text-slate-500",
};

/** Hiring emails published by small and mid-size employers: draft a CV email to them in Gmail. */
export default function RecruitersTab() {
  const [items, setItems] = useState<Contact[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [running, setRunning] = useState(false);
  const [status, setStatus] = useState("new");
  const [inbox, setInbox] = useState("all");
  const [search, setSearch] = useState("");
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [researching, setResearching] = useState<number | null>(null);

  const openPreview = async (id: number) => {
    setResearching(id);
    try {
      setPreview(await req<Preview>(`/api/recruiters/${id}/preview`));
    } finally {
      setResearching(null);
    }
  };

  const refresh = () => {
    const qs = new URLSearchParams({ status, inbox, search, limit: "500" });
    return req<{ items: Contact[]; counts: Record<string, number>; task: { running: boolean } }>(`/api/recruiters?${qs}`)
      .then((r) => {
        setItems(r.items);
        setCounts(r.counts);
        setRunning(r.task.running);
      })
      .catch(() => undefined);
  };

  useEffect(() => {
    const t = setTimeout(refresh, 250);
    return () => clearTimeout(t);
  }, [status, inbox, search]);

  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(refresh, 4000);
    return () => clearInterval(timer);
  }, [running, status, inbox, search]);

  const total = Object.values(counts).reduce((a, b) => a + b, 0);

  const harvest = async () => {
    const r = await req<{ message: string }>("/api/recruiters/harvest", { method: "POST", body: JSON.stringify({ sites: 1500 }) });
    setMessage(r.message);
    setRunning(true);
  };

  const draft = async (ids: number[]) => {
    setBusy(true);
    try {
      const r = await req<{ message: string; problems?: string[] }>("/api/recruiters/drafts", {
        method: "POST",
        body: JSON.stringify({ ids }),
      });
      setMessage(r.message + (r.problems?.length ? ` (${r.problems.length} problems: ${r.problems.join("; ")})` : ""));
      setPicked(new Set());
      await refresh();
    } finally {
      setBusy(false);
    }
  };

  const checkSent = async () => {
    setBusy(true);
    try {
      const r = await req<{ message: string }>("/api/recruiters/refresh", { method: "POST" });
      setMessage(r.message);
      await refresh();
    } finally {
      setBusy(false);
    }
  };

  const setOne = async (id: number, s: string) => {
    await req(`/api/recruiters/${id}`, { method: "PATCH", body: JSON.stringify({ status: s }) });
    void refresh();
  };

  const toggle = (id: number) => {
    const next = new Set(picked);
    if (next.has(id)) next.delete(id);
    else if (next.size < 5) next.add(id);
    setPicked(next);
  };

  const pickable = items.filter((c) => c.status === "new");

  return (
    <section className="space-y-4">
      <div className="space-y-3 rounded-xl border border-slate-800 bg-[#111722] p-4 text-xs">
        <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
          <EnvelopeSimple size={18} /> Recruiter emails
        </div>
        <p className="text-slate-400">
          HR and recruiter emails that small and mid-size employers published themselves: a named HR / talent person on
          their own site or in a job ad (shown first), then team inboxes like careers@ or hr@. info@ / hello@ inboxes
          are left out, nothing is guessed, and big corporates, consultancies and recruitment agencies are excluded.
          Every Scan + Discover also searches for new ones. Before each email, the company is researched so the email
          only names a role that is really open, and otherwise talks about your experience in their field. "Create Gmail drafts" puts a ready email with your CV (and the cover
          letter, when one was written for that job) into your Gmail Drafts. You read it and press Send yourself. Limited
          to 5 a day so your Gmail stays well clear of any spam flags.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={() => void harvest()}
            disabled={running}
            className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-500 px-3 py-2 font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
          >
            <MagnifyingGlass size={14} /> {running ? "Finding emails..." : "Find recruiter emails"}
          </button>
          <button
            onClick={() => void draft([...picked])}
            disabled={busy || picked.size === 0}
            className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 font-semibold text-amber-200 hover:bg-amber-500/20 disabled:opacity-50"
          >
            {busy ? "Researching + drafting..." : `Create Gmail drafts (${picked.size})`}
          </button>
          <button
            onClick={() => void checkSent()}
            disabled={busy}
            className="rounded-lg border border-slate-700 px-3 py-2 text-slate-300 hover:bg-slate-800 disabled:opacity-50"
            title="Marks drafted contacts as sent once Gmail's Sent folder has your email to them"
          >
            Check what I sent
          </button>
          <span className="ml-auto text-slate-400">
            {total.toLocaleString()} contacts · {counts.new ?? 0} new · {counts.drafted ?? 0} drafted · {counts.sent ?? 0} sent
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search company, email or location..."
            className="w-72 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2"
          />
          <select value={status} onChange={(e) => setStatus(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-900 px-2 py-2">
            <option value="new">New</option>
            <option value="drafted">Drafted</option>
            <option value="sent">Sent</option>
            <option value="skip">Skipped</option>
            <option value="all">All</option>
          </select>
          <select value={inbox} onChange={(e) => setInbox(e.target.value)} className="rounded-lg border border-slate-700 bg-slate-900 px-2 py-2">
            <option value="all">All inboxes</option>
            <option value="person">HR people (named recruiters / HR)</option>
            <option value="hiring">Team inboxes (careers@, hr@...)</option>
          </select>
          {pickable.length > 0 && (
            <button
              onClick={() => setPicked(new Set(pickable.slice(0, 5).map((c) => c.id)))}
              className="text-sky-300 hover:underline"
            >
              Select top 5
            </button>
          )}
          {picked.size > 0 && (
            <button onClick={() => setPicked(new Set())} className="text-slate-400 hover:underline">Clear</button>
          )}
        </div>
        {message && <div className="text-sky-300">{message}</div>}
      </div>

      <div className="overflow-x-auto rounded-xl border border-slate-800 bg-[#111722]">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-800 text-slate-500">
            <tr>
              <th className="p-3" />
              <th className="p-3">Company</th>
              <th className="p-3">Email</th>
              <th className="p-3">Type</th>
              <th className="p-3">Found on</th>
              <th className="p-3">Job it's for</th>
              <th className="p-3">Status</th>
              <th className="p-3" />
            </tr>
          </thead>
          <tbody>
            {items.length === 0 && (
              <tr>
                <td colSpan={8} className="p-6 text-center text-slate-500">
                  No contacts here yet. Press "Find recruiter emails".
                </td>
              </tr>
            )}
            {items.map((c) => {
              const [label, style] = INBOX[c.role_based] ?? INBOX[1];
              return (
                <tr key={c.id} className="border-b border-slate-800/60 hover:bg-slate-800/30">
                  <td className="p-3">
                    <input type="checkbox" disabled={c.status !== "new"} checked={picked.has(c.id)} onChange={() => toggle(c.id)} />
                  </td>
                  <td className="p-3 text-slate-200">
                    {c.company_name}
                    {Boolean(c.applied_before) && <span className="ml-1.5 rounded bg-violet-500/15 px-1.5 py-0.5 text-violet-300">applied before</span>}
                    {c.location && <div className="truncate text-slate-500">{c.location.slice(0, 60)}</div>}
                  </td>
                  <td className="p-3 font-mono text-slate-300">
                    {c.contact_name && <div className="font-sans text-slate-200">{c.contact_name}</div>}
                    {c.email}
                  </td>
                  <td className="p-3"><span className={`rounded px-1.5 py-0.5 ${style}`}>{label}</span></td>
                  <td className="p-3">
                    <a href={c.source_url} target="_blank" rel="noreferrer" className="text-sky-300 hover:underline">
                      {KIND[c.kind] ?? c.kind}
                    </a>
                  </td>
                  <td className="max-w-[220px] truncate p-3 text-slate-400">
                    {c.job_title ? (
                      <a href={c.job_url ?? "#"} target="_blank" rel="noreferrer" className="hover:underline">{c.job_title}</a>
                    ) : (
                      <span className="text-slate-600">best open role / general</span>
                    )}
                  </td>
                  <td className={`p-3 font-medium ${STATUS[c.status]}`}>{c.status}</td>
                  <td className="whitespace-nowrap p-3">
                    <button
                      onClick={() => void openPreview(c.id)}
                      disabled={researching !== null}
                      className="mr-3 text-sky-300 hover:underline disabled:opacity-50"
                      title="Researches the company first (live job page, their website, web search, Gemma) - takes a minute the first time"
                    >
                      {researching === c.id ? "Researching..." : "Preview"}
                    </button>
                    {c.status === "new" && (
                      <button onClick={() => void draft([c.id])} disabled={busy} className="mr-3 text-amber-300 hover:underline">Draft</button>
                    )}
                    {c.status !== "skip" && c.status !== "sent" && (
                      <button onClick={() => void setOne(c.id, "skip")} className="text-slate-500 hover:underline">Skip</button>
                    )}
                    {c.status === "skip" && (
                      <button onClick={() => void setOne(c.id, "new")} className="text-slate-400 hover:underline">Restore</button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {preview && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4" onClick={() => setPreview(null)}>
          <div className="max-h-[85vh] w-full max-w-2xl overflow-auto rounded-xl border border-slate-700 bg-[#111722] p-5 text-xs"
            onClick={(e) => e.stopPropagation()}>
            {preview.what_they_do && (
              <div className="mb-3 rounded-lg bg-slate-900/70 p-3 text-slate-300">
                <span className="font-semibold text-slate-200">What they do: </span>{preview.what_they_do}
                {preview.tech_company === false && <div className="mt-1 text-rose-300">Not a tech company - drafting will skip it.</div>}
                {preview.job_closed && <div className="mt-1 text-amber-300">The linked job has closed, so the email doesn't mention it.</div>}
              </div>
            )}
            <div className="text-slate-400">To: <span className="text-slate-200">{preview.to}</span></div>
            <div className="mt-1 text-slate-400">Subject: <span className="text-slate-200">{preview.subject}</span></div>
            <div className="mt-1 text-slate-400">Attachments: <span className="text-slate-200">{preview.attachments.join(", ") || "none"}</span></div>
            <pre className="mt-4 whitespace-pre-wrap font-sans text-sm leading-relaxed text-slate-200">{preview.body}</pre>
            <button onClick={() => setPreview(null)} className="mt-4 rounded-lg border border-slate-700 px-3 py-1.5 text-slate-300 hover:bg-slate-800">Close</button>
          </div>
        </div>
      )}
    </section>
  );
}
