import { HistoryEntry, Json, REPLAY, Run, Snapshot, fmtInt, fmtTime, plural, post } from "../api";

// Every table version, newest first. Versions that hold a snapshot can be
// opened; the others (create, schema change, expiry) only changed metadata.

type Props = {
  ds: string;
  snaps: Snapshot[];
  history: HistoryEntry[];
  viewed: string | null; // null: the current snapshot
  onView: (id: string | null) => void;
  run: Run;
  busy: boolean;
};

type Gap = { from: number; to: number; what: string };

function describe(h: HistoryEntry, s?: Snapshot): string {
  const d: Json = h.detail || {};
  switch (h.operation) {
    case "create":
      return "empty table";
    case "append":
      return `${plural(s?.summary.added_rows || 0, "row")} added`;
    case "upsert": {
      const inserted = (d.rows || 0) - (d.replaced_rows || 0);
      return [d.replaced_rows ? `${plural(d.replaced_rows, "row")} updated` : "", inserted ? `${fmtInt(inserted)} inserted` : ""]
        .filter(Boolean)
        .join(", ");
    }
    case "delete":
      return `${plural(d.deleted_rows || 0, "row")} deleted`;
    case "compact":
      return `${plural(d.input_files || 0, "file")} into ${fmtInt(d.output_files)}`;
    case "schema":
      return (d.changes || []).join("; ");
    case "expire":
      return `${plural((d.expired_snapshot_ids || []).length, "snapshot")} expired`;
    case "rollback":
      return "older snapshot restored";
    default:
      return "";
  }
}

export default function Timeline({ ds, snaps, history, viewed, onView, run, busy }: Props) {
  const byId = new Map(snaps.map((s) => [s.snapshot_id, s]));
  const current = snaps.find((s) => s.current);
  const latest = history[history.length - 1]?.version;
  const viewedId = viewed ?? current?.snapshot_id;

  const items: (HistoryEntry | Gap)[] = [];
  for (const h of [...history].reverse()) {
    const gone =
      h.metadata === "deleted"
        ? "metadata swept"
        : h.snapshot_id && !byId.has(h.snapshot_id)
          ? "snapshot expired"
          : null;
    const prev = items[items.length - 1];
    if (gone && prev && "what" in prev && prev.what === gone) prev.from = h.version;
    else items.push(gone ? { from: h.version, to: h.version, what: gone } : h);
  }

  const act = (label: string, path: string, body: unknown) =>
    run(label, () => post(`/api/${ds}/${path}`, body))
      .then(() => onView(null))
      .catch(() => {});

  return (
    <aside className="timeline" aria-labelledby="timeline-title">
     <div className="timeline-body">
      <div className="timeline-head">
        <h2 id="timeline-title">Commits</h2>
        <span className="muted">{plural(snaps.length, "snapshot")}</span>
      </div>
      <ol className="commits" aria-label="Table versions, newest first">
        {items.map((h) => {
          if ("what" in h) {
            return (
              <li key={`gap-${h.to}`} className="commit quiet">
                <span className="commit-v">{h.from === h.to ? `v${h.to}` : `v${h.from}–${h.to}`}</span>
                <span className="commit-what">{h.what}</span>
              </li>
            );
          }
          const s = h.snapshot_id ? byId.get(h.snapshot_id) : undefined;
          const inner = (
            <>
              <span className="commit-v">v{h.version}</span>
              <span className="commit-op">
                <i className={`op op-${h.operation}`} aria-hidden="true" />
                {h.operation}
                {s?.current && <span className="badge">{h.version === latest ? "current" : "current data"}</span>}
              </span>
              <span className="commit-time">{h.timestamp_ms ? fmtTime(h.timestamp_ms) : ""}</span>
              <span className="commit-what">{describe(h, s)}</span>
            </>
          );
          return (
            <li key={h.version}>
              {s ? (
                <button
                  className="commit"
                  aria-pressed={s.snapshot_id === viewedId}
                  onClick={() => onView(s.current ? null : s.snapshot_id)}
                  title={`Read the table as of snapshot ${s.snapshot_id}`}
                >
                  {inner}
                </button>
              ) : (
                <div className="commit quiet">{inner}</div>
              )}
            </li>
          );
        })}
      </ol>
      {!REPLAY && (
        <div className="timeline-actions">
          <button className="btn" disabled={busy} onClick={() => act("Append rows", "append", { rows: 500 })}>
            Append rows
          </button>
          <button className="btn" disabled={busy} onClick={() => act("Compact", "compact", {})}>
            Compact
          </button>
          <button className="btn" disabled={busy} onClick={() => act("Expire snapshots", "expire", { retain_last: 3 })}>
            Expire all but 3
          </button>
        </div>
      )}
     </div>
    </aside>
  );
}
