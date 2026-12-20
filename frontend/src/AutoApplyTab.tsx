import { useCallback, useEffect, useState } from "react";
import type { JobItem } from "./types";

interface Attempt {
  id: number;
  job_id: number;
  company_name: string;
  title: string;
  outcome: string;
  run_dir: string;
  progress?: {
    phase: string;
    channel?: "email" | "web";
    reason: string;
    steps: number;
    photos?: number;
    fields: number;
    verified: number;
    required: number;
    required_verified: number;
  } | null;
  started_at: string;
  finished_at: string;
}

interface Schedule {
  enabled: boolean;
  preparation_model?: string;
  browser_model?: string;
  application_countries?: string[];
  email_applications: boolean;
  applied_today: number;
  daily_cap: number;
  batch: number;
  gemini_keys_available: boolean | null;
}

interface Run {
  id: number;
  requested_count: number;
  review_mode: number;
  status: string;
  started_at: string;
  finished_at: string;
  applied: number;
  skipped: number;
  needs_you: number;
  attempts: Attempt[];
}

const OUTCOME_STYLE: Record<string, { text: string; cls: string }> = {
  running: { text: "in progress…", cls: "text-sky-300" },
  applied: { text: "applied", cls: "text-emerald-300" },
  blocked: { text: "skipped", cls: "text-slate-400" },
  needs_you: { text: "needs you", cls: "text-amber-300" },
  aborted: { text: "stopped in review", cls: "text-amber-300" },
  model_unavailable: { text: "model unavailable", cls: "text-amber-300" },
  error: { text: "error", cls: "text-rose-300" },
};

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, { headers: { "Content-Type": "application/json" }, ...init });
  return res.json() as Promise<T>;
}

interface Shot {
  step: number;
  action: string;
  state: string;
}

function StepPhotos({ attempt, count, active }: { attempt: number; count: number; active: boolean }) {
  const [opened, setOpened] = useState(false);
  const [photos, setPhotos] = useState<Shot[]>([]);
  const [position, setPosition] = useState<number | null>(null);
  const [problem, setProblem] = useState("");
  const endpoint = "/api/auto-apply/attempts/" + attempt + "/vision";
  useEffect(() => {
    if (!opened) return;
    const controller = new AbortController();
    const refresh = async () => {
      try {
        const result = await req<{ steps?: Shot[] }>(endpoint, { signal: controller.signal, cache: "no-store" });
        if (!result.steps?.length) throw new Error();
        setPhotos(result.steps);
        setProblem("");
      } catch {
        if (!controller.signal.aborted) setProblem("Photos are available only on this Mac while the run files are retained.");
      }
    };
    void refresh();
    const timer = active ? window.setInterval(refresh, 5000) : undefined;
    return () => { controller.abort(); if (timer) clearInterval(timer); };
  }, [opened, active, count, endpoint]);
  const index = Math.min(position ?? (photos.length - 1), photos.length - 1);
  const shot = photos[index];
  return (
    <div className="pt-1">
      <button type="button" aria-expanded={opened} className="font-medium text-sky-300 hover:underline" onClick={() => setOpened(!opened)}>
        {opened ? "Hide Gemini photos" : "View Gemini photos (" + count + ")"}
      </button>
      {opened && (
        <div className="mt-2 max-w-3xl rounded-lg border border-slate-700 bg-slate-950 p-3">
          {problem ? <p className="text-amber-300">{problem}</p> : shot ? (
            <>
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <span className="mr-auto text-slate-200">
                  Photo {index + 1} of {photos.length} · {shot.action || "Inspecting page"} · {shot.state}
                </span>
                <button type="button" className="rounded border border-slate-600 px-2 py-1 text-slate-100 disabled:opacity-40" disabled={!index} onClick={() => setPosition(index - 1)}>Previous</button>
                <button type="button" className="rounded border border-slate-600 px-2 py-1 text-slate-100 disabled:opacity-40" disabled={index === photos.length - 1} onClick={() => setPosition(index + 1)}>Next</button>
                <button type="button" className="px-2 py-1 text-sky-300 disabled:opacity-50" disabled={position === null} onClick={() => setPosition(null)}>Latest</button>
              </div>
              <input type="range" aria-label="Select page photo" min="0" max={photos.length - 1} value={index} onChange={(e) => setPosition(Number(e.target.value))} className="mb-2 w-full accent-sky-400" />
              <a href={endpoint + "/" + shot.step} target="_blank" rel="noreferrer">
                <img alt={"Masked application page before Gemini step " + shot.step} src={endpoint + "/" + shot.step} className="max-h-[62vh] w-full rounded object-contain" />
              </a>
              <p className="mt-2 text-slate-400">Gemini saw this masked page before the step. Open the image for the full size.</p>
            </>
          ) : <span className="text-slate-400">Loading photos…</span>}
        </div>
      )}
    </div>
  );
}

/** Auto Apply: pick how many, start a run, watch each application's outcome. */
export default function AutoApplyTab({ onOpenTab }: { onOpenTab: (tab: "workday" | "other") => void }) {
  const [count, setCount] = useState(5);
  const [review, setReview] = useState(false);
  const [queue, setQueue] = useState<JobItem[]>([]);
  const [platforms, setPlatforms] = useState<string[]>([]);
  const [runs, setRuns] = useState<Run[]>([]);
  const [schedule, setSchedule] = useState<Schedule | null>(null);
  const [activeRun, setActiveRun] = useState<number | null>(null);
  const [message, setMessage] = useState("");

  const refresh = useCallback(async () => {
    const [q, r, s] = await Promise.all([
      req<{ items: JobItem[]; platforms: string[] }>(`/api/auto-apply/queue?count=${count}`),
      req<{ active_run_id: number | null; runs: Run[] }>("/api/auto-apply/runs"),
      req<Schedule>("/api/auto-apply/schedule"),
    ]);
    setSchedule(s);
    setQueue(q.items);
    setPlatforms(q.platforms);
    setRuns(r.runs);
    setActiveRun(r.active_run_id);
  }, [count]);

  useEffect(() => {
    void refresh();
    const t = setInterval(() => void refresh(), 5000);
    return () => clearInterval(t);
  }, [refresh]);

  const start = async () => {
    const res = await req<{ ok: boolean; message: string }>("/api/auto-apply/run", {
      method: "POST",
      body: JSON.stringify({ count, review }),
    });
    setMessage(res.message);
    void refresh();
  };

  const stop = async () => {
    const res = await req<{ ok: boolean; message: string }>("/api/auto-apply/stop", { method: "POST" });
    setMessage(res.message);
  };

  return (
    <section className="space-y-4">
      <div className="rounded-xl border border-slate-800 bg-[#111722] p-5">
        {schedule && (
          <div className="mb-5 flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-slate-800 pb-3 text-xs text-slate-300">
            <span className={schedule.enabled ? "font-medium text-emerald-300" : "font-medium text-amber-300"}>
              {schedule.enabled ? "Automatic runs on" : "Automatic runs paused"}
            </span>
            <span>{schedule.applied_today} of {schedule.daily_cap} today</span>
            <span>Up to {schedule.batch} per scheduled run</span>
            <span>{schedule.email_applications ? "Forms and email" : "Forms only"}</span>
            {schedule.browser_model && <span className="text-sky-300">{schedule.preparation_model} prepares · {schedule.browser_model} navigates, fills and checks</span>}
            {schedule.gemini_keys_available !== true && <span className="text-amber-300">Gemini unavailable</span>}
          </div>
        )}
        <div className="flex flex-wrap items-end gap-5">
          <label className="block">
            <span className="mb-1 block text-xs font-medium text-slate-300">Apply to jobs from</span>
            <select className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100" value="other" onChange={() => undefined}>
              <option value="other">Other Portals</option>
              <option value="workday" disabled>
                Workday — manual only
              </option>
            </select>
          </label>
          <label className="block">
            <span className="mb-1 block text-xs font-medium text-slate-300">Applications this run</span>
            <input
              type="number"
              min={1}
              max={200}
              value={count}
              onChange={(e) => setCount(Math.max(1, Math.min(200, Number(e.target.value) || 1)))}
              className="w-28 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100"
            />
          </label>
          <label className="inline-flex cursor-pointer items-center gap-2 pb-2 text-xs text-slate-300">
            <input type="checkbox" checked={review} onChange={(e) => setReview(e.target.checked)} />
            Review before advancing or sending
          </label>
          {activeRun === null ? (
            <button onClick={start} disabled={schedule?.gemini_keys_available !== true} className="rounded-lg disabled:cursor-not-allowed disabled:opacity-50 bg-emerald-600 px-5 py-2 text-sm font-medium text-white hover:bg-emerald-500">
              Start live run
            </button>
          ) : (
            <button onClick={stop} className="rounded-lg bg-rose-600 px-5 py-2 text-sm font-medium text-white hover:bg-rose-500">
              Stop run #{activeRun}
            </button>
          )}
          <a href="/answer-bank" className="ml-auto text-xs text-sky-300 hover:text-sky-200">
            Edit answer bank →
          </a>
        </div>
        {schedule?.application_countries && <p className="mt-3 text-xs text-slate-300">
          UK, Europe, Singapore, Malaysia and Canada · Work authorisation in India only · Sponsorship needed abroad
        </p>}
        {message && <p className="mt-3 text-xs text-sky-300">{message}</p>}
        <p className="mt-3 text-xs text-slate-400">
          Takes the best-scoring unapplied jobs from{" "}
          <button className="text-sky-300 underline" onClick={() => onOpenTab("other")}>
            Other Portals
          </button>{" "}
          on {platforms.join(", ")} and company sites. The bot checks each step and waits for confirmation.
          {schedule?.email_applications && " For verified email routes, it sends your CV and cover letter. “Email sent” means Gmail accepted the message."}
          {" "}If a site needs a human check, the bot continues with other jobs.
          {review && " Review mode waits for an APPROVE or ABORT file in each attempt folder."}
        </p>
      </div>

      <div className="rounded-xl border border-slate-800 bg-[#111722]">
        <div className="flex items-center justify-between border-b border-slate-800 px-4 py-3">
          <h2 className="text-sm font-semibold text-white">Next in queue</h2>
          <span className="text-xs text-slate-400">jobs that fail the eligibility check are skipped automatically</span>
        </div>
        <table className="w-full text-left text-xs">
          <thead className="text-slate-400">
            <tr>
              <th className="px-4 py-2">#</th>
              <th className="px-4 py-2">Role</th>
              <th className="px-4 py-2">Company</th>
              <th className="px-4 py-2">Score</th>
              <th className="px-4 py-2">Location</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800">
            {queue.map((j, i) => (
              <tr key={j.id}>
                <td className="px-4 py-2 text-slate-500">{i + 1}</td>
                <td className="px-4 py-2">
                  <a href={j.apply_url} target="_blank" rel="noreferrer" className="text-slate-100 hover:text-sky-300">
                    {j.title}
                  </a>
                </td>
                <td className="px-4 py-2 text-slate-300">{j.company_name}</td>
                <td className="px-4 py-2 text-slate-300">{j.fit_score}</td>
                <td className="px-4 py-2 text-slate-400">{j.location}</td>
              </tr>
            ))}
            {queue.length === 0 && (
              <tr>
                <td colSpan={5} className="px-4 py-4 text-slate-500">
                  No unapplied jobs on supported platforms right now.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      <div className="rounded-xl border border-slate-800 bg-[#111722] p-4">
        <h2 className="mb-3 text-sm font-semibold text-white">Run history</h2>
        {runs.length === 0 && <p className="text-xs text-slate-500">No runs yet.</p>}
        <div className="space-y-4">
          {runs.map((r) => (
            <div key={r.id} className="rounded-lg border border-slate-800 p-3">
              <div className="mb-2 flex flex-wrap gap-4 text-xs text-slate-300">
                <strong className="text-white">Run #{r.id}</strong>
                <span>{r.status}</span>
                <span>
                  {r.applied}/{r.requested_count} applied · {r.skipped} skipped · {r.needs_you} need you
                </span>
                {r.review_mode === 1 && <span className="text-amber-300">review mode</span>}
                <span className="text-slate-500">{r.started_at.replace("T", " ").slice(0, 16)} UTC</span>
              </div>
              <ul className="space-y-1 text-xs">
                {r.attempts.map((a) => {
                  const o = OUTCOME_STYLE[a.outcome] || { text: a.outcome, cls: "text-slate-400" };
                  return (
                    <li key={a.id} className="py-1">
                      <div className="flex flex-wrap gap-x-3 gap-y-1">
                        <span className={`w-44 ${o.cls}`}>
                          {a.outcome === "applied" && a.progress?.channel === "email" ? "Email sent" : o.text}
                        </span>
                        <span className="text-slate-200">{a.title}</span>
                        <span className="text-slate-400">{a.company_name}</span>
                      </div>
                      {a.progress && (
                        <div className="mt-1 space-y-1 sm:ml-[11.75rem]">
                          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-slate-400">
                            {a.outcome === "running" && <span className="text-sky-300">{a.progress.phase}</span>}
                            {a.progress.fields > 0 && (
                              <>
                                <span className={a.progress.required_verified === a.progress.required ? "text-emerald-300" : "text-amber-300"}>
                                  {a.progress.required_verified}/{a.progress.required} required verified
                                </span>
                                <span>{a.progress.verified}/{a.progress.fields} fields verified</span>
                                <span>{a.progress.steps} {a.progress.steps === 1 ? "step" : "steps"} checked</span>
                              </>
                            )}
                          </div>
                          {a.progress.reason && <p className="break-words text-amber-200">{a.progress.reason}</p>}
                          {!!a.progress.photos && <StepPhotos attempt={a.id} count={a.progress.photos} active={a.outcome === "running"} />}
                        </div>
                      )}
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}
