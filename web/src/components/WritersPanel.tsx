import { useState } from "react";
import { FloeEvent, Json, REPLAY, Run, fmtCell, fmtInt, fmtTime, plural, post } from "../api";
import ClaimMap from "./ClaimMap";

// Real threads committing to the same table on disk, and what the commit
// protocol did about it.

export type Lab = { kind: "race" | "writers" | "crash"; data: Json } | null;

const EVENT: Record<string, string> = {
  "commit.start": "started",
  "commit.conflict": "lost the claim on",
  "commit.retry": "rebased, trying again",
  "commit.success": "committed",
  "commit.failed": "refused",
  "commit.ambiguous": "unclear claim, checking",
  "gc.orphans": "orphan sweep",
  "gc.expire": "deleted expired files",
  "lab.crash": "writer killed",
};

type Props = { ds: string; lab: Lab; setLab: (l: Lab) => void; events: FloeEvent[]; run: Run; busy: boolean; onSeeChange: (from: string, to: string) => void };

export default function WritersPanel({ ds, lab, setLab, events, run, busy, onSeeChange }: Props) {
  const [writers, setWriters] = useState(6);
  const [commits, setCommits] = useState(4);
  const start = (kind: "race" | "writers" | "crash", label: string, body: unknown) =>
    run(label, () => post(`/api/${ds}/lab/${kind}`, body))
      .then((data) => setLab({ kind, data }))
      .catch(() => {});
  const log = events.filter((e) => e.dataset === ds && e.kind !== "commit.start").slice(-60).reverse();

  return (
    <>
      {!REPLAY && (
        <div className="lab-controls">
          <button className="btn primary" disabled={busy} onClick={() => start("race", "Racing two updates", { scenario: "same_row" })}>
            Race two updates to one row
          </button>
          <button className="btn" disabled={busy} onClick={() => start("race", "Racing two appends", { scenario: "appends" })}>
            Race two appends
          </button>
          <button className="btn" disabled={busy} onClick={() => start("crash", "Killing a writer", {})}>
            Kill a writer mid-commit
          </button>
          <span className="lab-many">
            <label>
              Writers
              <input type="number" min={1} max={16} value={writers} onChange={(e) => setWriters(clamp(+e.target.value, 1, 16))} />
            </label>
            <label>
              Commits each
              <input type="number" min={1} max={20} value={commits} onChange={(e) => setCommits(clamp(+e.target.value, 1, 20))} />
            </label>
            <button
              className="btn"
              disabled={busy}
              onClick={() => start("writers", `Running ${writers} writers`, { writers, commits, rows: 50 })}
            >
              Run writers
            </button>
          </span>
        </div>
      )}

      {!lab && (
        <div className="empty">
          <h3>No race run yet</h3>
          <p>
            Start one to see two threads build on the same version and claim the next one at the same moment. The store lets
            exactly one of them have it.
          </p>
        </div>
      )}
      {lab?.kind === "race" && <Race x={lab.data} onSeeChange={onSeeChange} />}
      {lab?.kind === "writers" && <Many x={lab.data} />}
      {lab?.kind === "crash" && <Crash x={lab.data} />}

      {!REPLAY && (
        <details className="log">
          <summary>Live commit log</summary>
          <ol className="events" aria-label="Commit events, newest first">
            {log.length === 0 && <li className="muted">Events appear here as commits happen.</li>}
            {log.map((e) => (
              <li key={e.seq}>
                <span className="muted">{fmtTime(e.ts_ms)}</span>
                <span className="muted">{e.thread.startsWith("AnyIO") ? "api" : e.thread}</span>
                <span>
                  {e.operation ? `${e.operation} ` : ""}
                  {EVENT[e.kind] || e.kind}
                  {e.version ? ` v${e.version}` : ""}
                  {e.attempts > 1 ? `, attempt ${e.attempts}` : ""}
                </span>
              </li>
            ))}
          </ol>
        </details>
      )}
    </>
  );
}

const clamp = (n: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, Number.isFinite(n) ? Math.round(n) : lo));

function Race({ x, onSeeChange }: { x: Json; onSeeChange: Props["onSeeChange"] }) {
  const names = Object.keys(x.writers).sort();
  const winner = names.find((n) => x.writers[n].attempts === 1);
  const refused = names.find((n) => x.writers[n].outcome === "refused");
  const row = x.row;
  return (
    <section aria-labelledby="race-title">
      <h3 id="race-title">{row ? "Two updates to one row" : "Two appends"}</h3>
      <p className="lede">
        Both writers built on v{x.base_version} and claimed v{x.base_version + 1} together.{" "}
        {refused ? (
          <>
            <strong>{winner}</strong> won. <strong>{refused}</strong> was refused: its new value was worked out from a row that had
            already been replaced.
          </>
        ) : (
          <>
            <strong>{winner}</strong> won. The other lost the claim, checked that the two appends do not conflict, and landed on
            the next version without rewriting its data.
          </>
        )}
      </p>
      <ClaimMap events={x.events} writers={names} base={x.base_version} />
      {row && (
        <p className="outcome">
          {row.column} for {Object.entries(row.key).map(([k, v]) => `${k} ${v}`).join(", ")} was {fmtCell(row.before)} and is now{" "}
          <strong>{row.after.map(fmtCell).join(", ")}</strong>.{" "}
          {winner && (
            <button className="link" onClick={() => onSeeChange(x.base_snapshot_id, x.writers[winner].snapshot_id)}>
              See the change
            </button>
          )}
        </p>
      )}
      {!row && (
        <p className="outcome">
          The table went from {fmtInt(x.rows_before)} to <strong>{fmtInt(x.rows_after)}</strong> rows. Both batches are in.
        </p>
      )}
      <div className="lanes">
        {names.map((n) => (
          <div key={n} className="lane">
            <h4>
              {n} <span className={`verdict ${x.writers[n].outcome}`}>{x.writers[n].outcome}</span>
            </h4>
            <ol>
              {x.events
                .filter((e: Json) => e.writer === n)
                .map((e: Json, i: number) => (
                  <li key={i}>
                    <span className="lane-ms">{e.ms.toFixed(1)} ms</span>
                    <span>{step(e)}</span>
                  </li>
                ))}
            </ol>
            {row && (
              <p>
                Wanted {row.column} = <strong>{fmtCell(row.writes[n])}</strong>
              </p>
            )}
          </div>
        ))}
      </div>
    </section>
  );
}

function step(e: Json): string {
  switch (e.kind) {
    case "commit.start":
      return `starts ${e.operation} on v${e.base_version}`;
    case "commit.conflict":
      return `loses the claim on v${e.version}`;
    case "commit.retry":
      return `no conflict, rebases onto v${e.new_base}`;
    case "commit.success":
      return `claims v${e.version}`;
    case "commit.failed":
      return `refused: ${String(e.message).replace(/ by version (\d+) \((\w+)\)/, " by v$1")}`;
    default:
      return e.kind;
  }
}

function Many({ x }: { x: Json }) {
  const names = Array.from({ length: x.writers }, (_, i) => `writer-${i}`);
  const count = (w: string, k: string) => x.events.filter((e: Json) => e.writer === w && e.kind === k).length;
  const busiest = Math.max(...names.map((n) => count(n, "commit.success")));
  return (
    <section aria-labelledby="many-title">
      <h3 id="many-title">{plural(x.writers, "writer")} appending at once</h3>
      <p className="lede">
        <strong>{plural(x.acked, "commit")}</strong> landed on {plural(x.version - x.base_version, "version")}.{" "}
        {plural(x.conflicts, "claim")} {x.conflicts === 1 ? "was" : "were"} lost and retried
        {x.failed ? `; ${fmtInt(x.failed)} gave up` : "; none gave up"}. The unluckiest commit needed{" "}
        {plural(x.max_attempts, "attempt")}, and the busiest writer landed {busiest}.
      </p>
      <ClaimMap events={x.events} writers={names} base={x.base_version} />
      <p className="muted">Threads in one process, for illustration. The measured throughput under Evidence uses separate processes.</p>
    </section>
  );
}

function Crash({ x }: { x: Json }) {
  if (!x.crashed)
    return <p>That commit needed fewer writes than the point picked for the crash, so it finished normally. Try again.</p>;
  const [op, path] = x.operation;
  return (
    <section aria-labelledby="crash-title">
      <h3 id="crash-title">A writer killed mid-commit</h3>
      <p className="lede">
        It died {x.write_landed ? "just after" : "just before"} write {x.crashed_at_write}. Readers see the{" "}
        <strong>{x.outcome === "new" ? "new" : "old"} version</strong>, v{x.version_after}, with {plural(x.rows_after, "row")} (
        {fmtInt(x.rows_before)} before). There is no state in between.
      </p>
      <ol className="writes">
        {x.writes.map(([o, p]: string[], i: number) => (
          <li key={i} className={i + 1 === x.crashed_at_write ? "died" : ""}>
            <code>{p}</code>
            {i + 1 === x.crashed_at_write && <strong> {x.write_landed ? "written, then killed" : "killed before this"}</strong>}
            {o === "put_if_absent" && <span className="muted"> the claim</span>}
          </li>
        ))}
      </ol>
      <p className="muted">
        {x.outcome === "new"
          ? `The ${op === "put_if_absent" ? "claim landed" : "claim had already landed"}, so the commit counts even though the writer never heard back.`
          : x.leftover_files.length
            ? `${plural(x.leftover_files.length, "leftover file")} stayed on disk, and no snapshot points at ${x.leftover_files.length === 1 ? "it" : "them"}. The sweep removes them once the writer's lease runs out.`
            : `Nothing reached the disk (${path}).`}
      </p>
    </section>
  );
}
