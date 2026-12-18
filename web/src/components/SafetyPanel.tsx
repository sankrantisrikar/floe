import { useEffect, useState } from "react";
import { Json, get } from "../api";

// Results of the last real test run, read from results/test-report.json.
// Nothing here is typed by hand: if the file is missing, the panel says so.

export default function SafetyPanel({ tick }: { tick: number }) {
  const [r, setR] = useState<Json | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    get("/api/results").then(setR).catch((e) => setErr(e.message));
  }, [tick]);

  const report = r?.test_report;
  return (
    <section className="panel" aria-labelledby="safety-title">
      <div className="panel-head">
        <h2 id="safety-title">Safety properties</h2>
        {report && (
          <span className="muted">
            last run {new Date(report.generated_at).toLocaleString()}, commit {report.git_commit?.slice(0, 7)}
            {report.git_dirty ? " (uncommitted changes)" : ""}, Hypothesis profile {report.hypothesis_profile}
          </span>
        )}
      </div>
      {err && <p className="bad-text">{err}</p>}
      {r && !report && (
        <p>
          No test report yet. Run <code>make test</code> to write <code>results/test-report.json</code>, then refresh.
        </p>
      )}
      {report && (
        <ol className="props">
          {Object.entries(report.properties).map(([n, p]: [string, Json]) => {
            const state = p.tests === 0 ? "none" : p.failed > 0 ? "fail" : "pass";
            return (
              <li key={n} className={`prop prop-${state}`}>
                <span className="prop-n">{n}</span>
                <span className="prop-name">{p.name}</span>
                <span className="prop-state">
                  {state === "pass" ? "passing" : state === "fail" ? `${p.failed} failing` : "no tests"}
                </span>
                <span className="prop-detail muted">
                  {p.passed} tests, {Number(p.examples || 0).toLocaleString()} generated cases or checked states,{" "}
                  {p.duration_s?.toFixed?.(0) ?? p.duration_s}s
                </span>
              </li>
            );
          })}
        </ol>
      )}
      {report && (
        <p className="muted small">
          {report.totals.passed} passed, {report.totals.failed} failed, {report.totals.skipped} skipped. Simulation
          seeds per workload: {report.sim_seeds}. {report.hardware || report.platform}.
        </p>
      )}
    </section>
  );
}
