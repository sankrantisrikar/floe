import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, FloeEvent, HistoryEntry, Json, Snapshot, fmtBytes, fmtInt, get, post, subscribe } from "./api";
import IceCore from "./components/IceCore";
import FileLayout from "./components/FileLayout";
import ScanFunnel from "./components/ScanFunnel";
import ConcurrencyLab from "./components/ConcurrencyLab";
import SchemaHistory from "./components/SchemaHistory";
import SafetyPanel from "./components/SafetyPanel";
import DemoMode, { DemoApi } from "./components/DemoMode";

type Theme = "dark" | "light";

export type Selection = { travel: number | null; diffFrom: number | null; diffTo: number | null };

export default function App() {
  const params = new URLSearchParams(location.search);
  const [theme, setTheme] = useState<Theme>(
    () => (params.get("theme") as Theme) || (localStorage.getItem("floe-theme") as Theme) || "dark",
  );
  const [datasets, setDatasets] = useState<Json[]>([]);
  const [ds, setDs] = useState<string>(
    () => params.get("dataset") || localStorage.getItem("floe-dataset") || "trips",
  );
  const [summary, setSummary] = useState<Json | null>(null);
  const [snaps, setSnaps] = useState<Snapshot[]>([]);
  const [history, setHistory] = useState<HistoryEntry[]>([]);
  const [sel, setSel] = useState<Selection>({ travel: null, diffFrom: null, diffTo: null });
  const [tick, setTick] = useState(0);
  const [events, setEvents] = useState<FloeEvent[]>([]);
  const [missing, setMissing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [demoOn, setDemoOn] = useState(params.get("demo") === "1");
  const [filter, setFilter] = useState(params.get("filter") || "");
  const refreshTimer = useRef<number | null>(null);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("floe-theme", theme);
  }, [theme]);

  useEffect(() => {
    localStorage.setItem("floe-dataset", ds);
    setSel({ travel: null, diffFrom: null, diffTo: null });
  }, [ds]);

  useEffect(() => {
    get("/api/datasets").then(setDatasets).catch((e) => setError(String(e.message || e)));
  }, [tick]);

  const refresh = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => {
    let live = true;
    Promise.all([get(`/api/${ds}/summary`), get(`/api/${ds}/snapshots`)])
      .then(([s, h]) => {
        if (!live) return;
        setSummary(s);
        setSnaps(h.snapshots);
        setHistory(h.history);
        setMissing(false);
        setError(null);
      })
      .catch((e) => {
        if (!live) return;
        if (e instanceof ApiError && e.status === 404) {
          setMissing(true);
          setSummary(null);
          setSnaps([]);
          setHistory([]);
        } else setError(String(e.message || e));
      });
    return () => {
      live = false;
    };
  }, [ds, tick]);

  // Live events: keep the latest 300, and refresh views shortly after commits land.
  useEffect(
    () =>
      subscribe((evs) => {
        setEvents((old) => {
          const last = old.length ? old[old.length - 1].seq : 0;
          return [...old, ...evs.filter((e) => e.seq > last)].slice(-300);
        });
        if (evs.some((e) => e.kind === "commit.success" || e.kind.startsWith("gc."))) {
          if (refreshTimer.current) window.clearTimeout(refreshTimer.current);
          refreshTimer.current = window.setTimeout(refresh, 250);
        }
      }),
    [refresh],
  );

  const run = useCallback(
    async (label: string, fn: () => Promise<Json>) => {
      setBusy(label);
      setError(null);
      try {
        const out = await fn();
        refresh();
        return out;
      } catch (e: Json) {
        setError(`${label}: ${e.message || e}`);
        throw e;
      } finally {
        setBusy(null);
      }
    },
    [refresh],
  );

  const reset = () => run("Load demo data", () => post(`/api/demo/reset?dataset=${ds}`));

  const current = useMemo(() => snaps.find((s) => s.current) || null, [snaps]);
  const meta = datasets.find((d) => d.name === ds);

  const demoApi: DemoApi = {
    ds,
    snaps: () => snaps,
    run,
    setSel,
    setFilter,
    refresh,
  };

  return (
    <div className="app">
      <header className="masthead">
        <div className="brand">
          <span className="wordmark" aria-label="Floe">
            floe
          </span>
          <span className="tagline">Atomic tables on plain files</span>
        </div>
        <nav className="dataset-switch" aria-label="Dataset">
          {datasets.map((d) => (
            <button
              key={d.name}
              className={d.name === ds ? "seg on" : "seg"}
              aria-pressed={d.name === ds}
              onClick={() => {
                setDs(d.name);
                setFilter("");
              }}
            >
              {d.title}
            </button>
          ))}
        </nav>
        <div className="masthead-actions">
          <button className="btn primary" onClick={() => setDemoOn(true)} disabled={demoOn}>
            Play 90-second demo
          </button>
          <button
            className="btn ghost"
            onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
            aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
          >
            {theme === "dark" ? "Light" : "Dark"}
          </button>
        </div>
      </header>

      <section className="statline" aria-live="polite">
        {summary ? (
          <>
            <Stat label="version" value={fmtInt(summary.version)} />
            <Stat label="snapshots" value={fmtInt(summary.snapshots)} />
            <Stat label="rows" value={fmtInt(summary.rows)} />
            <Stat label="data files" value={fmtInt(summary.files)} />
            <Stat label="data" value={fmtBytes(summary.storage.data.bytes)} />
            <Stat
              label="metadata"
              value={`${fmtBytes(summary.storage.metadata.bytes + summary.storage.log.bytes)} (${(
                (summary.storage.metadata_share_of_data || 0) * 100
              ).toFixed(1)}% of data)`}
            />
            <Stat label="partitioned by" value={summary.partition_spec.join(", ") || "nothing"} />
            <button className="btn ghost small" onClick={reset} disabled={!!busy}>
              Reset table
            </button>
          </>
        ) : missing ? (
          <div className="empty-hero">
            <p>
              No <strong>{meta?.title?.toLowerCase() || ds}</strong> table on disk yet. Loading creates it under{" "}
              <code>.demo/{ds}</code> with eight seeded appends.
            </p>
            <button className="btn primary" onClick={reset} disabled={!!busy}>
              Load demo data
            </button>
          </div>
        ) : (
          <span className="muted">Connecting to the API…</span>
        )}
        {busy && <span className="busy">{busy}…</span>}
      </section>
      {error && (
        <div className="error" role="alert">
          {error}
        </div>
      )}

      {summary && (
        <main className="grid">
          <IceCore ds={ds} snaps={snaps} history={history} sel={sel} setSel={setSel} run={run} />
          <div className="main-col">
            <FileLayout ds={ds} snapshotId={sel.travel} current={current} tick={tick} />
            <ScanFunnel
              ds={ds}
              snapshotId={sel.travel}
              examples={meta?.example_filters || []}
              filter={filter}
              setFilter={setFilter}
              tick={tick}
              run={run}
            />
            <div className="pair">
              <ConcurrencyLab ds={ds} events={events} run={run} />
              <SchemaHistory ds={ds} tick={tick} run={run} />
            </div>
            <SafetyPanel tick={tick} />
          </div>
        </main>
      )}
      {demoOn && <DemoMode api={demoApi} onClose={() => setDemoOn(false)} />}
      <footer className="foot">
        Single machine, local disk. Numbers on this page come from the API and from files in <code>results/</code>.
      </footer>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="stat">
      <span className="stat-value">{value}</span>
      <span className="stat-label">{label}</span>
    </div>
  );
}
