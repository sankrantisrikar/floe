import { useEffect, useState } from "react";
import { Json, fmtBytes, fmtInt, get } from "../api";

// The planner's work for one filter: how many files each stage kept, and why
// it skipped the rest. The numbers are the ScanPlan the library returned.

type Props = {
  ds: string;
  snapshotId: number | null;
  examples: string[];
  filter: string;
  setFilter: (f: string) => void;
  tick: number;
  run: (label: string, fn: () => Promise<Json>) => Promise<Json>;
};

export default function ScanFunnel({ ds, snapshotId, examples, filter, setFilter, tick }: Props) {
  const [draft, setDraft] = useState(filter);
  const [plan, setPlan] = useState<Json | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => setDraft(filter), [filter]);

  useEffect(() => {
    const q = new URLSearchParams({ filter });
    if (snapshotId != null) q.set("snapshot_id", String(snapshotId));
    get(`/api/${ds}/plan?${q}`)
      .then((p) => {
        setPlan(p);
        setErr(null);
      })
      .catch((e) => {
        setErr(e.message);
        setPlan(null);
      });
  }, [ds, filter, snapshotId, tick]);

  const stages = plan
    ? [
        { name: "Live files", n: plan.files_total, note: `${plan.manifests_total} manifests` },
        {
          name: "After manifest bounds",
          n: plan.files_after_manifests,
          note: `${plan.manifests_kept} of ${plan.manifests_total} manifests kept`,
        },
        { name: "After partition values", n: plan.files_after_partition, note: "" },
        { name: "After column stats", n: plan.files_after_stats, note: `${fmtBytes(plan.bytes_planned)} to read` },
      ]
    : [];
  const top = Math.max(1, plan?.files_total || 1);

  return (
    <section className="panel" aria-labelledby="plan-title">
      <div className="panel-head">
        <h2 id="plan-title">Scan planning</h2>
        {plan && (
          <span className="muted">
            planned in {plan.planning_ms.toFixed(2)} ms, read and filtered in {plan.read_ms.toFixed(0)} ms
          </span>
        )}
      </div>
      <form
        className="filter-form"
        onSubmit={(e) => {
          e.preventDefault();
          setFilter(draft.trim());
        }}
      >
        <label htmlFor="filter" className="sr-only">
          Filter
        </label>
        <input
          id="filter"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="Type a filter, e.g. fare > 40 and zone = 'Airport'"
          spellCheck={false}
          autoComplete="off"
        />
        <button className="btn primary" type="submit">
          Plan scan
        </button>
      </form>
      <div className="examples">
        {examples.map((x) => (
          <button key={x} className="chip" onClick={() => setFilter(x)}>
            {x}
          </button>
        ))}
        {filter && (
          <button className="chip ghost" onClick={() => setFilter("")}>
            Clear filter
          </button>
        )}
      </div>
      {err && <p className="bad-text">{err}</p>}
      {plan && (
        <div className="funnel-wrap">
          <ol className="funnel">
            {stages.map((s) => (
              <li key={s.name}>
                <span className="funnel-name">{s.name}</span>
                <span className="funnel-bar">
                  <span style={{ width: `${(s.n / top) * 100}%` }} />
                </span>
                <span className="funnel-n">{fmtInt(s.n)}</span>
                <span className="funnel-note">{s.note}</span>
              </li>
            ))}
          </ol>
          <div className="plan-facts">
            <p>
              <strong>{fmtInt(plan.files_total - plan.files_after_stats)}</strong> of {fmtInt(plan.files_total)} files
              skipped; <strong>{fmtInt(plan.matched_rows)}</strong> rows match out of{" "}
              {fmtInt(plan.rows_planned)} read.
            </p>
            <p className="muted small">
              Filter as planned: <code>{plan.filter}</code>
              <br />
              Projected onto partitions: <code>{plan.partition_filter}</code>
            </p>
          </div>
          {plan.skipped.length > 0 && (
            <details className="skips">
              <summary>Why files were skipped ({plan.skipped.length}{plan.skipped_truncated ? "+" : ""})</summary>
              <ul>
                {plan.skipped.slice(0, 40).map((s: Json, i: number) => (
                  <li key={i}>
                    <span className={`stage stage-${s.stage}`}>{s.stage}</span>
                    <span className="reason">{s.reason}</span>
                    <span className="muted small">
                      {s.files > 1 ? `${s.files} files, ` : ""}
                      {fmtInt(s.rows)} rows
                    </span>
                  </li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
    </section>
  );
}
