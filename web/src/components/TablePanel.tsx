import { Json, fmtBytes, fmtCell, fmtInt, plural, useGet } from "../api";
import { Loading, Problem } from "./bits";

// The table as one snapshot sees it: its files, and the first rows in them.

export default function TablePanel({ ds, viewed, currentId, tick }: { ds: string; viewed: string | null; currentId: string | null; tick: number }) {
  const q = viewed ? `?snapshot_id=${viewed}` : "";
  const files = useGet(`/api/${ds}/files${q}`, tick);
  const rows = useGet(`/api/${ds}/plan${q}`, tick);
  if (files.error) return <Problem>{files.error}</Problem>;
  if (!files.data) return <Loading>Reading the file list</Loading>;
  const layout = files.data;
  const shown = viewed ?? currentId;
  const widest = Math.max(1, ...layout.partitions.map((p: Json) => p.bytes + 1500 * p.files.length));

  return (
    <>
      <section aria-labelledby="files-title">
        <div className="section-head">
          <h3 id="files-title">Parquet files</h3>
          <span className="muted">
            {plural(layout.files, "file")}, {plural(layout.rows, "row")}, {fmtBytes(layout.bytes)}
          </span>
        </div>
        {layout.files === 0 ? (
          <p className="muted">This snapshot has no files. Append rows to write some.</p>
        ) : (
          <>
            <div className="parts">
              {layout.partitions.map((p: Json) => (
                <div className="part" key={p.partition}>
                  <span className="part-label" title={p.partition}>
                    {p.partition}
                  </span>
                  <span className="part-files" role="img" aria-label={`${plural(p.files.length, "file")}, ${fmtBytes(p.bytes)}`}>
                    {p.files.map((f: Json) => (
                      <span
                        key={f.path}
                        className={f.added_snapshot_id === shown ? "file fresh" : "file"}
                        style={{ width: `${(f.bytes / widest) * 100}%` }}
                        title={`${f.path}\n${plural(f.rows, "row")}, ${fmtBytes(f.bytes)}, written under schema ${f.schema_id}`}
                      />
                    ))}
                  </span>
                  <span className="part-size">{plural(p.files.length, "file")}</span>
                </div>
              ))}
            </div>
            <p className="legend">
              <span>
                <i className="file fresh" /> written by this commit
              </span>
              <span>
                <i className="file" /> shared with earlier snapshots
              </span>
            </p>
          </>
        )}
      </section>
      <section aria-labelledby="rows-title">
        <div className="section-head">
          <h3 id="rows-title">Rows</h3>
          {rows.data && (
            <span className="muted">
              first {fmtInt(rows.data.sample.length)} of {fmtInt(rows.data.matched_rows)}
            </span>
          )}
        </div>
        {rows.error && <Problem>{rows.error}</Problem>}
        {rows.data && <RowTable columns={rows.data.columns} rows={rows.data.sample} label="Sample rows" />}
      </section>
    </>
  );
}

export function RowTable({ columns, rows, label }: { columns: string[]; rows: Json[]; label: string }) {
  if (!rows.length) return <p className="muted">No rows.</p>;
  return (
    <div className="scroll" tabIndex={0} role="region" aria-label={label}>
      <table className="data">
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c} scope="col">
                {c}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              {columns.map((c) => (
                <td key={c} className={r[c] == null ? "null" : typeof r[c] === "number" ? "num" : undefined}>
                  {fmtCell(r[c])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
