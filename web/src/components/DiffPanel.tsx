import { useEffect, useState } from "react";
import { HistoryEntry, Json, Snapshot, fmtCell, fmtInt, plural, useGet } from "../api";
import { Loading, Problem } from "./bits";
import { RowTable } from "./TablePanel";

// What changed between two snapshots. By default: what the opened commit did.

type Props = {
  ds: string;
  snaps: Snapshot[];
  history: HistoryEntry[];
  viewed: string | null;
  from: string | null; // chosen start; null: the snapshot before the opened one
  setFrom: (id: string | null) => void;
  tick: number;
};

export default function DiffPanel({ ds, snaps, history, viewed, from, setFrom, tick }: Props) {
  const to = snaps.find((s) => (viewed ? s.snapshot_id === viewed : s.current));
  const earlier = to ? snaps.filter((s) => s.sequence < to.sequence) : [];
  const start = earlier.find((s) => s.snapshot_id === from) ?? earlier[earlier.length - 1];
  const version = (s: Snapshot) => history.find((h) => h.snapshot_id === s.snapshot_id)?.version ?? "?";
  const { data: d, error, stale } = useGet(
    to && start ? `/api/${ds}/row-diff?from_id=${start.snapshot_id}&to_id=${to.snapshot_id}&limit=12` : null,
    tick,
  );
  const [showAdded, setShowAdded] = useState(true);
  useEffect(() => setShowAdded(true), [to?.snapshot_id]);

  if (!to) return <p className="muted">The table has no snapshots yet. Append rows to create one.</p>;
  if (!start) return <p className="muted">v{version(to)} is the oldest snapshot kept, so there is nothing before it to compare with. Open a later commit.</p>;

  const s: Json = d?.schema;
  const schemaChanged = s && s.added.length + s.dropped.length + s.renamed.length + s.retyped.length > 0;

  return (
    <>
      <div className="diff-pick">
        <label htmlFor="diff-from">From</label>
        <select id="diff-from" value={start.snapshot_id} onChange={(e) => setFrom(e.target.value)}>
          {[...earlier].reverse().map((x) => (
            <option key={x.snapshot_id} value={x.snapshot_id}>
              v{version(x)} {x.operation}
            </option>
          ))}
        </select>
        <span>
          to <strong>v{version(to)} {to.operation}</strong>
          {to.current && (version(to) === history[history.length - 1]?.version ? ", current" : `, read with today's columns (v${history[history.length - 1]?.version})`)}
        </span>
      </div>
      {error && <Problem>{error}</Problem>}
      {!d && !error && <Loading>Comparing snapshots</Loading>}
      {d?.too_large && (
        <p>
          The files these snapshots do not share hold {plural(d.rows_to_compare, "row")}, which is over the limit for a row
          comparison. Pick two closer snapshots.
        </p>
      )}
      {d && !d.too_large && (
        <div aria-busy={stale}>
          <dl className="counts">
            <div>
              <dt>changed</dt>
              <dd>{fmtInt(d.changed)}</dd>
            </div>
            <div>
              <dt>added</dt>
              <dd>{fmtInt(d.added)}</dd>
            </div>
            <div>
              <dt>removed</dt>
              <dd>{fmtInt(d.removed)}</dd>
            </div>
            <p className="muted">
              Read {plural(d.files_read, "file")} and skipped {fmtInt(d.files_shared)} that both snapshots share.
              {d.rewritten_unchanged > 0 &&
                ` ${plural(d.rewritten_unchanged, "row")} moved to new files without changing.`}
            </p>
          </dl>

          {d.changed > 0 && (
            <section aria-labelledby="changed-title">
              <h3 id="changed-title">Changed rows</h3>
              <table className="data cells">
                <thead>
                  <tr>
                    <th scope="col">row</th>
                    <th scope="col">column</th>
                    <th scope="col">before</th>
                    <th scope="col">after</th>
                  </tr>
                </thead>
                <tbody>
                  {d.changed_rows.flatMap((r: Json, i: number) =>
                    r.cells.map((c: Json, j: number) => (
                      <tr key={`${i}-${j}`}>
                        <td>
                          {j === 0 &&
                            Object.entries(r.key)
                              .map(([k, v]) => `${k} ${v}`)
                              .join(", ")}
                        </td>
                        <td>{c.column}</td>
                        <td>
                          <del>{fmtCell(c.before)}</del>
                        </td>
                        <td>
                          <ins>{fmtCell(c.after)}</ins>
                        </td>
                      </tr>
                    )),
                  )}
                </tbody>
              </table>
              {d.changed > d.changed_rows.length && (
                <p className="muted">Showing {d.changed_rows.length} of {fmtInt(d.changed)} changed rows.</p>
              )}
            </section>
          )}

          {schemaChanged && (
            <section aria-labelledby="sdiff-title">
              <h3 id="sdiff-title">Schema changes</h3>
              <ul className="schema-diff">
                {s.renamed.map((x: Json) => (
                  <li key={`r${x.id}`}>
                    <del>{x.before}</del> is now <ins>{x.after}</ins> <span className="muted">same column, id {x.id}</span>
                  </li>
                ))}
                {s.retyped.map((x: Json) => (
                  <li key={`t${x.id}`}>
                    {x.name}: <del>{x.before}</del> is now <ins>{x.after}</ins> <span className="muted">id {x.id}</span>
                  </li>
                ))}
                {s.added.map((x: Json) => (
                  <li key={`a${x.id}`}>
                    <ins>{x.name}</ins> {x.type} added <span className="muted">new id {x.id}, null in older files</span>
                  </li>
                ))}
                {s.dropped.map((x: Json) => (
                  <li key={`d${x.id}`}>
                    <del>{x.name}</del> dropped <span className="muted">id {x.id}, never reused</span>
                  </li>
                ))}
              </ul>
              <p className="muted">No data file was rewritten for these. Columns are matched by id, not by name.</p>
            </section>
          )}

          {d.removed > 0 && (
            <section aria-labelledby="removed-title">
              <h3 id="removed-title">Removed rows</h3>
              <RowTable columns={d.columns} rows={d.removed_rows} label="Removed rows" />
            </section>
          )}
          {d.added > 0 && (
            <details open={showAdded} onToggle={(e) => setShowAdded(e.currentTarget.open)}>
              <summary>
                Added rows, first {d.added_rows.length} of {fmtInt(d.added)}
              </summary>
              <RowTable columns={d.columns} rows={d.added_rows} label="Added rows" />
            </details>
          )}
          {!schemaChanged && d.changed + d.added + d.removed === 0 && (
            <p>The rows are identical. This commit only changed how they are laid out in files.</p>
          )}
        </div>
      )}
    </>
  );
}
