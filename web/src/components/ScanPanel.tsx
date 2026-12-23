import { useEffect, useState } from "react";
import { Json, fmtBytes, fmtInt, plural, useGet } from "../api";
import { Loading, Problem } from "./bits";

// What the planner did for one filter: how many files each check left, and why
// it skipped the others. The numbers are the ScanPlan the library returned.

type Props = { ds: string; viewed: string | null; examples: string[]; filter: string; setFilter: (f: string) => void; tick: number };

export default function ScanPanel({ ds, viewed, examples, filter, setFilter, tick }: Props) {
  const [draft, setDraft] = useState(filter);
  useEffect(() => setDraft(filter), [filter]);
  const q = new URLSearchParams();
  if (filter) q.set("filter", filter);
  if (viewed) q.set("snapshot_id", viewed);
  const { data: p, error } = useGet(`/api/${ds}/plan${q.size ? `?${q}` : ""}`, tick);
  const stages: [string, number][] = p
    ? [
        ["in the snapshot", p.files_total],
        ["left by manifest bounds", p.files_after_manifests],
        ["left by partition values", p.files_after_partition],
        ["left by column statistics", p.files_after_stats],
      ]
    : [];

  return (
    <>
      <form
        className="filter-form"
        onSubmit={(e) => {
          e.preventDefault();
          setFilter(draft.trim());
        }}
      >
        <label htmlFor="filter">Filter</label>
        <input id="filter" value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="fare > 40 and zone = 'Airport'" spellCheck={false} autoComplete="off" />
        <button className="btn primary" type="submit">
          Plan scan
        </button>
      </form>
      <div className="examples">
        {examples.map((x) => (
          <button key={x} className="chip" aria-pressed={x === filter} onClick={() => setFilter(x === filter ? "" : x)}>
            {x}
          </button>
        ))}
      </div>
      {error && <Problem>{error}</Problem>}
      {!p && !error && <Loading>Planning</Loading>}
      {p && (
        <>
          <p className="lede">
            <strong>
              {fmtInt(p.files_total - p.files_after_stats)} of {plural(p.files_total, "file")} skipped
            </strong>{" "}
            without opening them. Reads {fmtBytes(p.bytes_planned)}; {plural(p.matched_rows, "row")} match out of{" "}
            {fmtInt(p.rows_planned)} read.
          </p>
          <ol className="funnel">
            {stages.map(([name, n]) => (
              <li key={name}>
                <span className="funnel-n">{fmtInt(n)}</span>
                <span>{name}</span>
                <span className="funnel-bar" aria-hidden="true">
                  <span style={{ width: `${(n / Math.max(1, p.files_total)) * 100}%` }} />
                </span>
              </li>
            ))}
          </ol>
          {filter && (
            <p className="muted">
              {p.partition_filter === "TRUE" ? (
                "This filter says nothing about the partition columns, so partitions cannot rule files out."
              ) : (
                <>
                  On partitions this filter becomes <code>{p.partition_filter}</code>
                </>
              )}
            </p>
          )}
          {p.skipped.length > 0 && (
            <section aria-labelledby="skips-title">
              <h3 id="skips-title">Why files were skipped</h3>
              <ul className="skips">
                {p.skipped.slice(0, 40).map((s: Json, i: number) => (
                  <li key={i}>
                    <span className="muted">{s.stage}</span>
                    <span>{s.reason}</span>
                    <span className="muted">{s.files > 1 ? plural(s.files, "file") : plural(s.rows, "row")}</span>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </>
  );
}
