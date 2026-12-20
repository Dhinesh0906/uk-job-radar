import { useEffect, useState } from "react";

interface Question {
  key: string;
  label: string;
  kind: string;
  help: string;
  value: string;
}

interface Section {
  title: string;
  questions: Question[];
}

interface AnswerBankResponse {
  sections: Section[];
  custom: Record<string, string>;
  files_found: Record<string, boolean>;
}

const inputCls =
  "w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100 focus:border-sky-500 focus:outline-none";

/** Standalone page (/answer-bank): every fact the auto-apply bot is allowed to use. */
export default function AnswerBankPage() {
  const [data, setData] = useState<AnswerBankResponse | null>(null);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [custom, setCustom] = useState<{ q: string; a: string }[]>([]);
  const [status, setStatus] = useState("");

  useEffect(() => {
    fetch("/api/answer-bank")
      .then((r) => r.json())
      .then((d: AnswerBankResponse) => {
        setData(d);
        const flat: Record<string, string> = {};
        d.sections.forEach((s) => s.questions.forEach((q) => (flat[q.key] = q.value)));
        setAnswers(flat);
        setCustom(Object.entries(d.custom).map(([q, a]) => ({ q, a })));
      })
      .catch(() => setStatus("Could not load the answer bank — is the server running?"));
  }, []);

  const save = async () => {
    setStatus("Saving…");
    const payload: Record<string, string> = { ...answers };
    custom.filter((c) => c.q.trim()).forEach((c) => (payload[`custom:${c.q.trim()}`] = c.a));
    const r = await fetch("/api/answer-bank", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ answers: payload }),
    });
    setStatus(r.ok ? `Saved at ${new Date().toLocaleTimeString()}` : "Save failed");
  };

  const set = (key: string, value: string) => setAnswers((prev) => ({ ...prev, [key]: value }));

  if (!data) {
    return <div className="min-h-screen bg-[#0b0f17] p-8 text-sm text-slate-300">{status || "Loading…"}</div>;
  }

  return (
    <div className="min-h-screen bg-[#0b0f17] text-slate-200">
      <header className="sticky top-0 z-10 border-b border-slate-800 bg-[#0b0f17]/95 backdrop-blur">
        <div className="mx-auto flex max-w-4xl items-center justify-between gap-4 px-5 py-3">
          <div>
            <h1 className="text-base font-semibold text-white">Answer Bank</h1>
            <p className="text-xs text-slate-400">
              The auto-apply bot fills every form and writes every cover letter only from these answers.
            </p>
          </div>
          <div className="flex items-center gap-3">
            <span className="text-xs text-slate-400">{status}</span>
            <a href="/" className="text-xs text-slate-400 hover:text-white">
              Dashboard
            </a>
            <button onClick={save} className="rounded-lg bg-sky-600 px-4 py-2 text-sm font-medium text-white hover:bg-sky-500">
              Save
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-4xl space-y-6 px-5 py-6">
        {Object.entries(data.files_found).some(([, ok]) => !ok) && (
          <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-200">
            Some files below were not found on disk — fix the path before running the bot.
          </div>
        )}

        {data.sections.map((section) => (
          <section key={section.title} className="rounded-xl border border-slate-800 bg-[#111722] p-5">
            <h2 className="mb-4 text-sm font-semibold text-white">{section.title}</h2>
            <div className="space-y-4">
              {section.questions.map((q) => {
                const value = answers[q.key] ?? "";
                const fileMissing = q.key in data.files_found && !data.files_found[q.key];
                return (
                  <label key={q.key} className="block">
                    <span className="mb-1 block text-xs font-medium text-slate-300">
                      {q.label}
                      {fileMissing && <span className="ml-2 text-amber-300">(file not found)</span>}
                    </span>
                    {q.kind === "textarea" ? (
                      <textarea rows={4} value={value} onChange={(e) => set(q.key, e.target.value)} className={inputCls} />
                    ) : q.kind.startsWith("select:") ? (
                      <select value={value} onChange={(e) => set(q.key, e.target.value)} className={inputCls}>
                        {q.kind
                          .slice("select:".length)
                          .split("|")
                          .map((opt) => (
                            <option key={opt} value={opt}>
                              {opt}
                            </option>
                          ))}
                      </select>
                    ) : (
                      <input value={value} onChange={(e) => set(q.key, e.target.value)} className={inputCls} />
                    )}
                    {q.help && <span className="mt-1 block text-[11px] text-slate-500">{q.help}</span>}
                  </label>
                );
              })}
            </div>
          </section>
        ))}

        <section className="rounded-xl border border-slate-800 bg-[#111722] p-5">
          <h2 className="mb-1 text-sm font-semibold text-white">Other questions</h2>
          <p className="mb-4 text-xs text-slate-400">
            Any question you've seen on application forms that isn't covered above. The bot will add new ones it meets here too.
          </p>
          <div className="space-y-3">
            {custom.map((c, i) => (
              <div key={i} className="grid gap-2 md:grid-cols-2">
                <input
                  value={c.q}
                  placeholder="Question"
                  onChange={(e) => setCustom((prev) => prev.map((x, j) => (j === i ? { ...x, q: e.target.value } : x)))}
                  className={inputCls}
                />
                <input
                  value={c.a}
                  placeholder="Your answer"
                  onChange={(e) => setCustom((prev) => prev.map((x, j) => (j === i ? { ...x, a: e.target.value } : x)))}
                  className={inputCls}
                />
              </div>
            ))}
            <button
              onClick={() => setCustom((prev) => [...prev, { q: "", a: "" }])}
              className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
            >
              + Add question
            </button>
          </div>
        </section>

        <div className="flex justify-end pb-10">
          <button onClick={save} className="rounded-lg bg-sky-600 px-5 py-2.5 text-sm font-medium text-white hover:bg-sky-500">
            Save answers
          </button>
        </div>
      </main>
    </div>
  );
}
