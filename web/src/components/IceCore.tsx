import { useEffect, useMemo, useState } from "react";
import { HistoryEntry, Json, Snapshot, fmtInt, fmtTime, get, post, shortId } from "../api";
import type { Selection } from "../App";

// The snapshot timeline drawn as an ice core: one stratum per table version,
// newest on top. Snapshot commits are bands whose thickness follows the rows
// they hold; metadata-only commits (schema changes, expiry) are thin seams.

type Props = {
  ds: string;
  snaps: Snapshot[];
  history: HistoryEntry[];
  sel: Selection;
  setSel: (s: Selection) => void;
  run: (label: string, fn: () => Promise<Json>) => Promise<Json>;
};

export default function IceCore({ ds, snaps, history, sel, setSel, run }: Props) {
  const [compare, setCompare] = useState(false);
  const [diff, setDiff] = useState<Json | null>(null);
  const [diffErr, setDiffErr] = useState<string | null>(null);
  const byId = useMemo(() => new Map(snaps.map((s) => [s.snapshot_id, s])), [snaps]);
  const maxRows = Math.max(1, ...snaps.map((s) => s.summary.total_rows || 0));

  // Newest first. Runs of versions whose snapshots were expired, or whose
  // metadata was swept, collapse into one seam each.
  type Run = { kind: "run"; from: number; to: number; what: string };
  const layers: (HistoryEntry | Run)[] = [];
  for (const h of [...history].reverse()) {
    const gone =
      h.metadata === "deleted"
        ? "metadata swept"
        : h.snapshot_id != null && !byId.has(h.snapshot_id)
          ? "snapshots since expired"
          : null;
    const prev = layers[layers.length - 1] as Run | undefined;
    if (gone && prev && "kind" in prev && prev.what === gone) prev.from = h.version;
    else if (gone) layers.push({ kind: "run", from: h.version, to: h.version, what: gone });
    else layers.push(h);
  }

  useEffect(() => {
    setDiff(null);
    setDiffErr(null);
    if (sel.diffFrom == null || sel.diffTo == null) return;
    get(`/api/${ds}/diff?from_id=${sel.diffFrom}&to_id=${sel.diffTo}`)
      .then(setDiff)
      .catch((e) => setDiffErr(e.message));
  }, [ds, sel.diffFrom, sel.diffTo]);

  const pick = (sid: number) => {
    if (compare) {
      if (sel.diffFrom == null || sel.diffTo != null) setSel({ ...sel, diffFrom: sid, diffTo: null });
      else if (sid !== sel.diffFrom) {
        const [a, b] = [byId.get(sel.diffFrom)!, byId.get(sid)!];
        const [from, to] = a.sequence < b.sequence ? [a, b] : [b, a];
        setSel({ ...sel, diffFrom: from.snapshot_id, diffTo: to.snapshot_id });
      }
      return;
    }
    const s = byId.get(sid);
    setSel({ ...sel, travel: s?.current || sel.travel === sid ? null : sid });
  };

  const travelling = sel.travel != null ? byId.get(sel.travel) : null;

  return (
    <aside className="panel core-panel" aria-labelledby="core-title">
      <div className="panel-head">
        <h2 id="core-title">Snapshots</h2>
        <label className="toggle">
          <input
            type="checkbox"
            checked={compare}
            onChange={(e) => {
              setCompare(e.target.checked);
              setSel({ ...sel, diffFrom: null, diffTo: null });
            }}
          />
          Compare two
        </label>
      </div>
      <p className="hint">
        {compare
          ? "Pick two snapshots to see which files and rows changed between them."
          : "Pick a snapshot to read the table as it was then. The newest is on top."}
      </p>

      <ol className="core" aria-label="Table versions, newest first">
        {layers.map((h) => {
          if ("kind" in h) {
            return (
              <li key={`run-${h.to}`} className="seam gone">
                <span>{h.from === h.to ? `v${h.to}` : `v${h.from} to v${h.to}`}</span>
                <span className="seam-text">{h.what}</span>
              </li>
            );
          }
          const s = h.snapshot_id != null ? byId.get(h.snapshot_id) : undefined;
          if (!s) {
            const what =
              h.operation === "schema"
                ? (h.detail?.changes || []).join("; ")
                : h.operation === "expire"
                  ? `expired ${(h.detail?.expired_snapshot_ids || []).length} snapshots`
                  : h.operation;
            return (
              <li key={h.version} className={`seam op-${h.operation}`}>
                <span>v{h.version}</span>
                <span className="seam-text">{what}</span>
              </li>
            );
          }
          const rows = s.summary.total_rows || 0;
          const thick = 18 + Math.round(34 * Math.sqrt(rows / maxRows));
          const picked =
            sel.travel === s.snapshot_id || sel.diffFrom === s.snapshot_id || sel.diffTo === s.snapshot_id;
          const delta = (s.summary.added_rows || 0) - (s.summary.removed_rows || 0);
          return (
            <li key={h.version}>
              <button
                className={`band op-${s.operation}${picked ? " picked" : ""}${s.current ? " current" : ""}`}
                style={{ minHeight: thick }}
                onClick={() => pick(s.snapshot_id)}
                aria-pressed={picked}
                title={`snapshot ${s.snapshot_id}`}
              >
                <span className="band-op">{s.operation}</span>
                <span className="band-meta">
                  v{h.version} · {fmtTime(s.timestamp_ms)}
                </span>
                <span className="band-rows">
                  {fmtInt(rows)} rows
                  {delta !== 0 && <em>{delta > 0 ? ` +${fmtInt(delta)}` : ` ${fmtInt(delta)}`}</em>}
                </span>
              </button>
            </li>
          );
        })}
      </ol>

      {travelling && !compare && (
        <div className="callout">
          <p>
            Reading snapshot <strong>{shortId(travelling.snapshot_id)}</strong> (v{travelling.sequence}), with
            the schema it was written under. Panels on the right show the table as of then.
          </p>
          <div className="row">
            <button className="btn small" onClick={() => setSel({ ...sel, travel: null })}>
              Back to now
            </button>
            <button
              className="btn small ghost"
              onClick={() =>
                run("Roll back", () => post(`/api/${ds}/rollback`, { snapshot_id: travelling.snapshot_id })).then(
                  () => setSel({ ...sel, travel: null }),
                )
              }
            >
              Make this current again
            </button>
          </div>
        </div>
      )}

      {compare && (diff || diffErr) && (
        <div className="callout">
          {diffErr ? (
            <p className="bad-text">{diffErr}</p>
          ) : (
            <>
              <p>
                From {shortId(diff.from)} to {shortId(diff.to)}: <strong>+{fmtInt(diff.added_rows)}</strong> rows in{" "}
                {diff.added_files.length} new files, <strong>-{fmtInt(diff.removed_rows)}</strong> rows in{" "}
                {diff.removed_files.length} removed files, {diff.unchanged_files} files shared.
              </p>
              <ul className="diff-list">
                {diff.added_files.slice(0, 6).map((f: Json) => (
                  <li key={f.path} className="add">
                    + {f.partition} ({fmtInt(f.rows)} rows)
                  </li>
                ))}
                {diff.removed_files.slice(0, 6).map((f: Json) => (
                  <li key={f.path} className="rem">
                    - {f.partition} ({fmtInt(f.rows)} rows)
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}
    </aside>
  );
}
