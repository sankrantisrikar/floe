import { useState } from "react";
import { FloeEvent, Json, fmtTime, post } from "../api";

// Real threads appending to the table on local disk at the same time, and a
// writer that is killed in the middle of its commit.

type Props = {
  ds: string;
  events: FloeEvent[];
  run: (label: string, fn: () => Promise<Json>) => Promise<Json>;
};

const KIND_LABEL: Record<string, string> = {
  "commit.start": "started",
  "commit.conflict": "lost the race",
  "commit.retry": "rebased, retrying",
  "commit.success": "committed",
  "commit.failed": "failed",
  "commit.ambiguous": "ambiguous claim",
  "gc.orphans": "orphan sweep",
  "gc.expire": "expired files deleted",
  "lab.crash": "writer killed",
};

export default function ConcurrencyLab({ ds, events, run }: Props) {
  const [writers, setWriters] = useState(8);
  const [commits, setCommits] = useState(5);
  const [result, setResult] = useState<Json | null>(null);
  const [crash, setCrash] = useState<Json | null>(null);

  const mine = events.filter((e) => e.dataset === ds && e.kind !== "commit.start").slice(-40).reverse();

  return (
    <section className="panel" aria-labelledby="lab-title">
      <div className="panel-head">
        <h2 id="lab-title">Concurrency lab</h2>
      </div>
      <div className="lab-controls">
        <label>
          Writers <strong>{writers}</strong>
          <input type="range" min={1} max={16} value={writers} onChange={(e) => setWriters(+e.target.value)} />
        </label>
        <label>
          Commits each <strong>{commits}</strong>
          <input type="range" min={1} max={20} value={commits} onChange={(e) => setCommits(+e.target.value)} />
        </label>
        <div className="row">
          <button
            className="btn primary"
            onClick={() =>
              run(`Run ${writers} writers`, () => post(`/api/${ds}/lab/writers`, { writers, commits, rows: 50 })).then(
                setResult,
              )
            }
          >
            Run writers
          </button>
          <button
            className="btn danger"
            onClick={() => run("Kill a writer mid-commit", () => post(`/api/${ds}/lab/crash`, {})).then(setCrash)}
          >
            Kill a writer mid-commit
          </button>
        </div>
      </div>
      {result && (
        <p className="lab-result">
          {result.writers} writers: <strong>{result.acked}</strong> commits landed, {result.failed} gave up,{" "}
          {result.conflicts} lost races were rebased and retried. {result.commits_per_s} commits/s on this machine; the
          slowest commit took {result.max_attempts} attempts. Table is now at v{result.version}.
        </p>
      )}
      {crash && (
        <p className={`lab-result ${crash.crashed ? "crash" : ""}`}>
          {crash.crashed ? (
            <>
              Killed {crash.write_landed ? "just after" : "just before"} write {crash.crashed_at_write} of its commit
              (<code>{crash.operation?.[0]}</code> <code className="path">{crash.operation?.[1]}</code>
              {crash.write_landed ? " landed" : " never reached the store"}). Readers see the{" "}
              <strong>{crash.outcome}</strong> version: v{crash.version_after},{" "}
              {crash.rows_after.toLocaleString()} rows (was {crash.rows_before.toLocaleString()}).
              {crash.outcome === "new"
                ? " The version claim landed before the crash, so the commit counts even though the writer never heard back."
                : ` It left ${crash.leftover_files.length} files behind (${crash.leftover_files
                    .map((p: string) => p.split("/")[0])
                    .join(", ")}). No snapshot points at them; its lease keeps the orphan sweep away until the lease expires.`}
            </>
          ) : (
            <>The commit finished in fewer writes than the one picked, so nothing was killed. Press the button again.</>
          )}
        </p>
      )}
      <ol className="events" aria-label="Live commit events" aria-live="off">
        {mine.length === 0 && <li className="muted">Commit events appear here as they happen.</li>}
        {mine.map((e) => (
          <li key={e.seq} className={`ev ev-${e.kind.replace(".", "-")}`}>
            <span className="ev-time">{fmtTime(e.ts_ms)}</span>
            <span className="ev-who">{e.thread.replace("AnyIO worker thread", "api")}</span>
            <span className="ev-what">
              {e.operation ? `${e.operation} ` : ""}
              {KIND_LABEL[e.kind] || e.kind}
              {e.version ? ` v${e.version}` : ""}
              {e.attempts > 1 ? ` after ${e.attempts} attempts` : ""}
            </span>
          </li>
        ))}
      </ol>
    </section>
  );
}
