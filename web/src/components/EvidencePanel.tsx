import { Json, fmtInt, useGet } from "../api";
import { Loading, Problem } from "./bits";

// Test and benchmark results, read from files that `make` targets wrote under
// results/. Nothing here is typed by hand; a missing file is reported as missing.

const pct = (x: number | null | undefined) => (x == null ? "?" : `${(x * 100).toFixed(1)}%`);
const day = (iso: string) => new Date(iso).toLocaleDateString("en-US", { year: "numeric", month: "short", day: "numeric" });

export default function EvidencePanel({ tick }: { tick: number }) {
  const { data: r, error } = useGet("/api/results", tick);
  if (error) return <Problem>{error}</Problem>;
  if (!r) return <Loading>Reading results</Loading>;
  const t = r.test_report;
  const b = r.benchmarks;
  const caught = r.mutants.filter((m: Json) => m.caught).length;
  const comp = ["trips", "payments", "orders"].map((d) => [d, b[`bench-compaction-${d}`]]).filter(([, x]) => x);
  const commits = b["bench-commits"];
  const base = b["bench-baseline"];

  return (
    <>
      <section aria-labelledby="tests-title">
        <h3 id="tests-title">Safety properties</h3>
        {t ? (
          <>
            <p className="lede">
              <strong>{fmtInt(t.totals.passed)} tests passed</strong>, {fmtInt(t.totals.failed)} failed
              {r.mutants.length > 0 && (
                <>
                  . The suite also caught <strong>{caught} of {r.mutants.length}</strong> versions of the library broken on purpose
                </>
              )}
              .
            </p>
            <div className="scroll">
              <table className="data">
                <thead>
                  <tr>
                    <th scope="col">property</th>
                    <th scope="col">tests</th>
                    <th scope="col">failed</th>
                    <th scope="col">generated cases</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(t.properties).map(([n, p]: [string, Json]) => (
                    <tr key={n}>
                      <td>{p.name}</td>
                      <td className="num">{fmtInt(p.tests)}</td>
                      <td className={p.failed ? "num bad" : "num"}>{fmtInt(p.failed)}</td>
                      <td className="num">{p.examples ? fmtInt(p.examples) : "seeds only"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <Source file="test-report.json" x={t} more={`${fmtInt(t.sim_seeds)} seeds per simulation, Hypothesis profile ${t.hypothesis_profile}`} />
          </>
        ) : (
          <p>
            No test report yet. Run <code>make test</code>, then reload.
          </p>
        )}
      </section>

      {base && (
        <section aria-labelledby="base-title">
          <h3 id="base-title">Against a plain folder of Parquet files</h3>
          <div className="scroll">
            <table className="data">
              <thead>
                <tr>
                  <th scope="col">measurement</th>
                  <th scope="col">plain folder</th>
                  <th scope="col">Floe</th>
                </tr>
              </thead>
              <tbody>
                {base.comparisons.map((c: Json) => (
                  <tr key={c.name}>
                    <td>{c.name}</td>
                    <td className="num">{c.plain_ms} ms</td>
                    <td className="num">{c.floe_ms} ms</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Source file="bench-baseline.json" x={base} more="medians" />
        </section>
      )}

      {comp.length > 0 && (
        <section aria-labelledby="comp-title">
          <h3 id="comp-title">Query time before and after compaction</h3>
          <div className="scroll">
            <table className="data">
              <thead>
                <tr>
                  <th scope="col">dataset</th>
                  <th scope="col">files</th>
                  <th scope="col">before</th>
                  <th scope="col">after</th>
                  <th scope="col">speed-up</th>
                </tr>
              </thead>
              <tbody>
                {comp.map(([d, c]: Json) => (
                  <tr key={d}>
                    <td>{d}</td>
                    <td className="num">
                      {fmtInt(c.files_before)} to {fmtInt(c.files_after)}
                    </td>
                    <td className="num">{c.query_ms_before} ms</td>
                    <td className="num">{c.query_ms_after} ms</td>
                    <td className="num">{c.speedup}×</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Source file="bench-compaction-*.json" x={comp[0][1]} more={`${fmtInt(comp[0][1].rows)} rows in ${comp[0][1].appends} appends`} />
        </section>
      )}

      {commits && (
        <section aria-labelledby="commits-title">
          <h3 id="commits-title">Commits per second as writers are added</h3>
          <div className="scroll">
            <table className="data">
              <thead>
                <tr>
                  <th scope="col">writers</th>
                  <th scope="col">commits/s</th>
                  <th scope="col">attempts per commit</th>
                  <th scope="col">busiest writer's share</th>
                </tr>
              </thead>
              <tbody>
                {commits.runs.map((x: Json) => (
                  <tr key={x.writers}>
                    <td className="num">{x.writers}</td>
                    <td className="num">{x.commits_per_s}</td>
                    <td className="num">{x.mean_attempts}</td>
                    <td className="num">{pct(x.top_writer_share)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p>Known limit: committing back to back, one writer takes nearly every version and starves the others.</p>
          <Source file="bench-commits.json" x={commits} more="separate processes, fsync on" />
        </section>
      )}
    </>
  );
}

function Source({ file, x, more }: { file: string; x: Json; more: string }) {
  return (
    <p className="muted source">
      <code>results/{file}</code>, {day(x.generated_at)}, commit {x.git_commit}
      {x.git_dirty ? " with uncommitted changes" : ""}, {more}. {x.hardware_line || x.platform}.
    </p>
  );
}
