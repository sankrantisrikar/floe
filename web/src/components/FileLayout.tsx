import { useEffect, useState } from "react";
import { Json, Snapshot, fmtBytes, fmtInt, get, shortId } from "../api";

// Files of one snapshot, grouped by partition. Each file is a block whose
// width follows its size; files added by the snapshot being viewed are marked.

type Props = { ds: string; snapshotId: number | null; current: Snapshot | null; tick: number };

export default function FileLayout({ ds, snapshotId, current, tick }: Props) {
  const [layout, setLayout] = useState<Json | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    const q = snapshotId != null ? `?snapshot_id=${snapshotId}` : "";
    get(`/api/${ds}/files${q}`)
      .then((l) => {
        setLayout(l);
        setErr(null);
      })
      .catch((e) => setErr(e.message));
  }, [ds, snapshotId, tick]);

  if (err) return <section className="panel"><p className="bad-text">{err}</p></section>;
  if (!layout) return <section className="panel" aria-busy="true" />;

  const viewed = snapshotId ?? current?.snapshot_id ?? null;
  // One strip per partition; the widest partition spans the full width.
  const widest = Math.max(1, ...layout.partitions.map((p: Json) => p.bytes + 2 * 1024 * p.files.length));

  return (
    <section className="panel" aria-labelledby="files-title">
      <div className="panel-head">
        <h2 id="files-title">File layout</h2>
        <span className="muted">
          {fmtInt(layout.files)} files, {fmtInt(layout.rows)} rows, {fmtBytes(layout.bytes)} in{" "}
          {layout.partitions.length} partitions
          {snapshotId != null && <> at snapshot {shortId(snapshotId)}</>}
        </span>
      </div>
      <div className="parts">
        {layout.partitions.map((p: Json) => (
          <div className="part" key={p.partition}>
            <div className="part-label" title={p.partition}>
              {p.partition}
            </div>
            <div className="part-files">
              {p.files.map((f: Json) => (
                <span
                  key={f.path}
                  className={`file${f.added_snapshot_id === viewed ? " fresh" : ""}`}
                  style={{ width: `${(f.bytes / widest) * 100}%` }}
                  title={`${f.path}\n${fmtInt(f.rows)} rows, ${fmtBytes(f.bytes)}\nschema ${f.schema_id}`}
                />
              ))}
            </div>
            <div className="part-size">
              {p.files.length} · {fmtBytes(p.bytes)}
            </div>
          </div>
        ))}
      </div>
      <p className="legend">
        <span className="file fresh swatch" /> added by the snapshot shown <span className="file swatch" /> carried
        over from earlier snapshots. Width follows file size; many thin blocks in one partition is the small-file problem compaction fixes.
      </p>
    </section>
  );
}
