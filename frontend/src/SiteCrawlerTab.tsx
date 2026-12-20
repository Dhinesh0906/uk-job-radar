import { useEffect, useState } from "react";
import { Globe, Stop } from "@phosphor-icons/react";

interface Crawl {
  id: string;
  url: string;
  depth: number;
  max_pages: number;
  use_ai: boolean;
  status: "running" | "stopping" | "done" | "failed" | "stopped";
  started_at: string;
  finished_at: string;
  pages: number;
  ai_pages: number;
  current: string;
  boards: string[];
  jobs_found: number;
  jobs_matched: number;
  jobs_new: number;
  fetched?: number;
  log: string[];
  visited?: string[];
  error: string;
}

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, { headers: { "Content-Type": "application/json" }, cache: "no-store", ...init });
  if (!res.ok) throw new Error(`API ${res.status}: ${await res.text()}`);
  return res.json() as Promise<T>;
}

const STATUS_STYLE: Record<string, string> = {
  running: "bg-sky-500/15 text-sky-300",
  stopping: "bg-amber-500/15 text-amber-300",
  done: "bg-emerald-500/15 text-emerald-300",
  failed: "bg-rose-500/15 text-rose-300",
  stopped: "bg-slate-700/50 text-slate-300",
};

/** Paste any website: Gemma crawls it several links deep and adds every job it finds, like a scan. */
export default function SiteCrawlerTab() {
  const [url, setUrl] = useState("");
  const [depth, setDepth] = useState(3);
  const [maxPages, setMaxPages] = useState(150);
  const [useAi, setUseAi] = useState(true);
  const [crawls, setCrawls] = useState<Crawl[]>([]);
  const [message, setMessage] = useState("");
  const [openId, setOpenId] = useState<string | null>(null);

  const refresh = () => req<{ items: Crawl[] }>("/api/site-crawl").then((r) => setCrawls(r.items)).catch(() => undefined);
  const anyRunning = crawls.some((c) => c.status === "running" || c.status === "stopping");

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(refresh, anyRunning ? 2000 : 10000);
    return () => clearInterval(timer);
  }, [anyRunning]);

  const start = async () => {
    const links = url.split(/[\s,]+/).map((u) => u.trim()).filter(Boolean);
    if (!links.length) return;
    for (const link of links) {
      const r = await req<{ ok: boolean; id?: string; message: string }>("/api/site-crawl", {
        method: "POST",
        body: JSON.stringify({ url: link, depth, max_pages: maxPages, use_ai: useAi }),
      });
      setMessage(r.message);
      if (r.id) setOpenId(r.id);
    }
    setUrl("");
    void refresh();
  };

  const stop = async (id: string) => {
    await req(`/api/site-crawl/${id}/stop`, { method: "POST" });
    void refresh();
  };

  return (
    <section className="space-y-4">
      <div className="space-y-3 rounded-xl border border-slate-800 bg-[#111722] p-4">
        <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
          <Globe size={18} /> Website crawler
        </div>
        <p className="text-xs text-slate-400">
          Paste any website: a company, a careers page, or a list or directory of companies. Gemma goes through it link
          by link, follows links inside links, and adds every job it finds, filtered just like the scan. Job boards it
          finds (Greenhouse, Lever, Ashby…) are added to the scanner, so every scan reads them from now on. You can paste
          several links at once.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <input
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && void start()}
            placeholder="https://example.com/careers"
            className="min-w-[280px] flex-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs"
          />
          <label className="flex items-center gap-1.5 text-xs text-slate-400">
            Depth
            <select value={depth} onChange={(e) => setDepth(Number(e.target.value))}
              className="rounded-lg border border-slate-700 bg-slate-900 px-2 py-2 text-xs">
              {[1, 2, 3, 4, 5, 6].map((d) => <option key={d} value={d}>{d} {d === 1 ? "link" : "links"} deep</option>)}
            </select>
          </label>
          <label className="flex items-center gap-1.5 text-xs text-slate-400">
            Max pages
            <select value={maxPages} onChange={(e) => setMaxPages(Number(e.target.value))}
              className="rounded-lg border border-slate-700 bg-slate-900 px-2 py-2 text-xs">
              {[50, 150, 300, 600, 1000].map((n) => <option key={n} value={n}>{n}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-1.5 text-xs text-slate-300">
            <input type="checkbox" checked={useAi} onChange={(e) => setUseAi(e.target.checked)} />
            Use Gemma
          </label>
          <button
            onClick={() => void start()}
            disabled={!url.trim()}
            className="rounded-lg bg-emerald-500 px-4 py-2 text-xs font-semibold text-slate-950 transition hover:bg-emerald-400 disabled:opacity-50"
          >
            Crawl
          </button>
        </div>
        {message && <div className="text-xs text-sky-300">{message}</div>}
      </div>

      {crawls.length === 0 && (
        <div className="rounded-xl border border-slate-800 bg-[#111722] p-6 text-center text-xs text-slate-500">No crawls yet.</div>
      )}

      {crawls.map((c) => {
        const live = c.status === "running" || c.status === "stopping";
        const opened = openId === c.id;
        return (
          <div key={c.id} className="rounded-xl border border-slate-800 bg-[#111722] p-4 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <span className={`rounded px-2 py-0.5 font-semibold ${STATUS_STYLE[c.status] || ""}`}>{c.status}</span>
                  <a href={c.url.startsWith("http") ? c.url : `https://${c.url}`} target="_blank" rel="noreferrer"
                    className="truncate font-medium text-slate-100 hover:underline">{c.url}</a>
                </div>
                <div className="mt-1 text-slate-500">
                  {new Date(c.started_at).toLocaleString()} · depth {c.depth} · up to {c.max_pages} pages
                  {c.use_ai ? " · Gemma on" : " · rules only"}
                </div>
              </div>
              <div className="flex items-center gap-4 text-slate-400">
                <span>Pages <strong className="text-slate-200">{c.pages}/{c.max_pages}</strong></span>
                <span>Read by Gemma <strong className="text-slate-200">{c.ai_pages}</strong></span>
                <span>Boards <strong className="text-sky-300">{c.boards.length}</strong></span>
                <span>Job links <strong className="text-slate-200">{c.jobs_found}</strong></span>
                {!live && <span>Matched <strong className="text-emerald-300">{c.jobs_matched}</strong></span>}
                {!live && <span>New <strong className="text-emerald-300">{c.jobs_new}</strong></span>}
                {live && (
                  <button onClick={() => void stop(c.id)} disabled={c.status === "stopping"}
                    className="inline-flex items-center gap-1 rounded-md border border-amber-500/40 px-2 py-1 text-amber-300 hover:bg-amber-500/10 disabled:opacity-50"
                    title="Stop crawling and save what was found so far">
                    <Stop size={12} /> Stop &amp; save
                  </button>
                )}
                <button onClick={() => setOpenId(opened ? null : c.id)} className="text-sky-300 hover:underline">
                  {opened ? "Hide" : "Details"}
                </button>
              </div>
            </div>
            {live && c.current && <div className="mt-2 truncate text-slate-500">Now: {c.current}</div>}
            {live && (
              <div className="mt-2 h-1.5 overflow-hidden rounded bg-slate-800">
                <div className="h-full bg-sky-500 transition-all" style={{ width: `${Math.min(100, (c.pages / c.max_pages) * 100)}%` }} />
              </div>
            )}
            {c.error && <div className="mt-2 text-rose-300">{c.error}</div>}
            {opened && (
              <div className="mt-3 grid gap-3 md:grid-cols-2">
                <div>
                  <div className="mb-1 font-semibold text-slate-300">Activity</div>
                  <div className="max-h-64 space-y-0.5 overflow-auto rounded bg-slate-900/60 p-2 text-slate-400">
                    {c.log.length ? c.log.map((l, i) => <div key={i}>{l}</div>) : <div>Working…</div>}
                    {c.boards.length > 0 && <div className="pt-1 text-sky-300">Boards: {c.boards.join(", ")}</div>}
                  </div>
                </div>
                <div>
                  <div className="mb-1 font-semibold text-slate-300">Pages visited ({c.visited?.length ?? 0})</div>
                  <div className="max-h-64 space-y-0.5 overflow-auto rounded bg-slate-900/60 p-2 text-slate-500">
                    {(c.visited || []).slice().reverse().map((v, i) => <div key={i} className="truncate">{v}</div>)}
                  </div>
                </div>
              </div>
            )}
          </div>
        );
      })}
    </section>
  );
}
