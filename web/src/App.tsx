import { KeyboardEvent, useCallback, useEffect, useRef, useState } from "react";
import { ApiError, FloeEvent, HistoryEntry, Json, REPLAY, Snapshot, fmtBytes, fmtInt, get, post, recordedPost, replay, subscribe } from "./api";
import Timeline from "./components/Timeline";
import TablePanel from "./components/TablePanel";
import DiffPanel from "./components/DiffPanel";
import WritersPanel, { Lab } from "./components/WritersPanel";
import ScanPanel from "./components/ScanPanel";
import SchemaPanel from "./components/SchemaPanel";
import EvidencePanel from "./components/EvidencePanel";
import Demo from "./components/Demo";
import { Loading } from "./components/bits";

const TABS = {
  table: "Rows and files",
  changes: "Changes",
  writers: "Writers",
  scan: "Scan plan",
  schema: "Schema",
  evidence: "Evidence",
} as const;
export type Tab = keyof typeof TABS;

type Theme = "dark" | "light";
type TableState = { summary: Json; snaps: Snapshot[]; history: HistoryEntry[] };

const params = new URLSearchParams(location.search);
const saved = (k: string) => {
  try {
    return localStorage.getItem(k);
  } catch {
    return null;
  }
};
const save = (k: string, v: string) => {
  try {
    localStorage.setItem(k, v);
  } catch {
    // Private browsing: the choice just does not persist.
  }
};
const systemTheme = (): Theme => (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");

export default function App() {
  const [theme, setTheme] = useState<Theme>(() => ((params.get("theme") || saved("floe-theme")) as Theme) || systemTheme());
  const [datasets, setDatasets] = useState<Json[]>([]);
  const [ds, setDs] = useState<string>(() => params.get("dataset") || (REPLAY ? "trips" : saved("floe-dataset")) || "trips");
  const [table, setTable] = useState<TableState | null>(null);
  const [missing, setMissing] = useState(false);
  const [viewed, setViewed] = useState<string | null>(null);
  const [from, setFrom] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>(() => (params.get("tab")! in TABS ? (params.get("tab") as Tab) : "table"));
  const [filter, setFilter] = useState(params.get("filter") || "");
  const [lab, setLab] = useState<Lab>(() => {
    const data = recordedPost("/lab/race");
    return data && { kind: "race", data };
  });
  const [events, setEvents] = useState<FloeEvent[]>([]);
  const [tick, setTick] = useState(0);
  const [error, setError] = useState<string | null>(null);
  // Kept apart from action errors: a load can fail while a reset replaces the table,
  // and the next load that works must clear it.
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [demoOn, setDemoOn] = useState(params.get("demo") === "1");
  const timer = useRef<number | null>(null);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);

  useEffect(() => {
    get("/api/datasets").then(setDatasets).catch((e) => setError(e.message));
  }, []);

  useEffect(() => {
    let live = true;
    Promise.all([get(`/api/${ds}/summary`), get(`/api/${ds}/snapshots`)])
      .then(([summary, h]) => {
        if (!live) return;
        setTable({ summary, snaps: h.snapshots, history: h.history });
        setMissing(false);
        setLoadError(null);
        // The opened snapshot may just have been expired, or the table reset.
        setViewed((v) => (v && h.snapshots.some((s: Snapshot) => s.snapshot_id === v) ? v : null));
      })
      .catch((e) => {
        if (!live) return;
        setTable(null);
        const gone = e instanceof ApiError && e.status === 404;
        setMissing(gone);
        setLoadError(gone ? null : `Could not open the table. ${e.message}`);
      });
    return () => {
      live = false;
    };
  }, [ds, tick]);

  const shownError = error ?? (busy ? null : loadError);

  const refresh = useCallback(() => setTick((t) => t + 1), []);

  // Live events: keep the latest 300, and reload shortly after commits land.
  useEffect(
    () =>
      subscribe((evs) => {
        setEvents((old) => {
          const last = old.length ? old[old.length - 1].seq : 0;
          return [...old, ...evs.filter((e) => e.seq > last)].slice(-300);
        });
        if (evs.some((e) => e.kind === "commit.success" || e.kind.startsWith("gc."))) {
          if (timer.current) window.clearTimeout(timer.current);
          timer.current = window.setTimeout(refresh, 250);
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
        // Every action commits something, so show the table as it is now.
        setViewed(null);
        setFrom(null);
        return out;
      } catch (e: Json) {
        setError(`${label} failed. ${e.message || e}`);
        throw e;
      } finally {
        setBusy(null);
        refresh();
      }
    },
    [refresh],
  );

  const chooseDataset = (name: string) => {
    save("floe-dataset", name);
    setDs(name);
    setTable(null);
    setMissing(false);
    setLoadError(null);
    setViewed(null);
    setFrom(null);
    setFilter("");
    setLab(null);
    setError(null);
  };
  const createTable = () => {
    setLab(null);
    setViewed(null);
    run("Creating the table", () => post(`/api/demo/reset?dataset=${ds}`, { batches: 4, rows: 500 })).catch(() => {});
  };
  const view = (id: string | null) => {
    setViewed(id);
    setFrom(null);
  };
  const show = useCallback((v: { tab: Tab; viewed?: string | null; from?: string | null }) => {
    setTab(v.tab);
    setViewed(v.viewed ?? null);
    setFrom(v.from ?? null);
  }, []);

  const info = datasets.find((d) => d.name === ds);
  const current = table?.snaps.find((s) => s.current) ?? null;
  const past = viewed ? table?.snaps.find((s) => s.snapshot_id === viewed && !s.current) : undefined;
  const pastVersion = past && table?.history.find((h) => h.snapshot_id === past.snapshot_id)?.version;

  const onTabKey = (e: KeyboardEvent) => {
    const keys = Object.keys(TABS) as Tab[];
    const move = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
    if (!move) return;
    e.preventDefault();
    const next = keys[(keys.indexOf(tab) + move + keys.length) % keys.length];
    setTab(next);
    document.getElementById(`tab-${next}`)?.focus();
  };

  return (
    <div className={demoOn ? "app with-demo" : "app"}>
      <header className="masthead">
        <h1>
          Parquet Tables <span>Floe storage explorer</span>
        </h1>
        {datasets.length > 1 && (
          <label className="picker">
            <span className="sr-only">Dataset</span>
            <select value={ds} disabled={demoOn || !!busy} onChange={(e) => chooseDataset(e.target.value)}>
              {datasets.map((d) => (
                <option key={d.name} value={d.name}>
                  {d.title}
                </option>
              ))}
            </select>
          </label>
        )}
        <button
          className="btn"
          onClick={() => {
            const next = theme === "dark" ? "light" : "dark";
            save("floe-theme", next);
            setTheme(next);
          }}
        >
          {theme === "dark" ? "Light" : "Dark"} theme
        </button>
        <button className="btn primary" onClick={() => setDemoOn(true)} disabled={demoOn}>
          Start guided demo
        </button>
      </header>

      {REPLAY && replay && (
        <p className="replay-note">
          <strong>Recorded run.</strong> These are real API responses captured on {new Date(replay.recorded_at).toLocaleDateString("en-US", { dateStyle: "long" })} at commit{" "}
          {replay.git_commit}, on synthetic data. Nothing is executing. To race writers yourself, clone the repository and run <code>make demo</code>.
        </p>
      )}

      {shownError && (
        <div className="error" role="alert">
          <span>{shownError}</span>
          {error ? (
            <button className="link" onClick={() => setError(null)}>
              Dismiss
            </button>
          ) : (
            <button className="link" onClick={refresh}>
              Try again
            </button>
          )}
        </div>
      )}

      {!table && !missing && !shownError && <Loading>Opening the table</Loading>}
      {missing && (
        <div className="empty first">
          <h2>No {info?.title?.toLowerCase() || ds} table yet</h2>
          <p>
            Create one from synthetic data. It is written as plain Parquet and JSON files under <code>.demo/{ds}</code>, so you can
            look at them on disk too.
          </p>
          <button className="btn primary" onClick={createTable} disabled={!!busy}>
            {busy ? "Creating the table…" : "Create table"}
          </button>
        </div>
      )}

      {table && (
        <main className="explorer">
          <Timeline ds={ds} snaps={table.snaps} history={table.history} viewed={viewed} onView={view} run={run} busy={!!busy} />
          <div className="work">
            <div className="status">
              {past ? (
                <>
                  <p>
                    Reading <strong>v{pastVersion}</strong>, an older snapshot, with the columns it had then.
                  </p>
                  <button className="btn" onClick={() => view(null)}>
                    Back to current
                  </button>
                  {!REPLAY && (
                    <button
                      className="btn"
                      disabled={!!busy}
                      onClick={() =>
                        run("Rolling back", () => post(`/api/${ds}/rollback`, { snapshot_id: past.snapshot_id }))
                          .then(() => view(null))
                          .catch(() => {})
                      }
                    >
                      Roll back to v{pastVersion}
                    </button>
                  )}
                </>
              ) : (
                <>
                  <p>
                    <strong>v{fmtInt(table.summary.version)}</strong>, current. {fmtInt(table.summary.rows)} rows in{" "}
                    {fmtInt(table.summary.files)} files ({fmtBytes(table.summary.bytes)}),{" "}
                    partitioned by {table.summary.partition_spec.join(" and ") || "nothing"}
                  </p>
                  {!REPLAY && (
                    <button className="btn" onClick={createTable} disabled={!!busy || demoOn}>
                      Start over
                    </button>
                  )}
                </>
              )}
              <span className="busy" role="status">
                {busy ? `${busy}…` : ""}
              </span>
            </div>
            <div className="tabs" role="tablist" aria-label="Views" onKeyDown={onTabKey}>
              {(Object.keys(TABS) as Tab[]).map((k) => (
                <button key={k} id={`tab-${k}`} role="tab" aria-selected={k === tab} aria-controls="panel" tabIndex={k === tab ? 0 : -1} onClick={() => setTab(k)}>
                  {TABS[k]}
                </button>
              ))}
            </div>
            <div className="panel" id="panel" role="tabpanel" aria-labelledby={`tab-${tab}`}>
              {tab === "table" && <TablePanel ds={ds} viewed={viewed} currentId={current?.snapshot_id ?? null} tick={tick} />}
              {tab === "changes" && (
                <DiffPanel ds={ds} snaps={table.snaps} history={table.history} viewed={viewed} from={from} setFrom={setFrom} tick={tick} />
              )}
              {tab === "writers" && (
                <WritersPanel
                  ds={ds}
                  lab={lab}
                  setLab={setLab}
                  events={events}
                  run={run}
                  busy={!!busy}
                  onSeeChange={(a, b) => show({ tab: "changes", viewed: b, from: a })}
                />
              )}
              {tab === "scan" && <ScanPanel ds={ds} viewed={viewed} examples={info?.example_filters || []} filter={filter} setFilter={setFilter} tick={tick} />}
              {tab === "schema" && <SchemaPanel ds={ds} viewedSchema={past?.schema_id ?? null} tick={tick} run={run} busy={!!busy} />}
              {tab === "evidence" && <EvidencePanel tick={tick} />}
            </div>
          </div>
        </main>
      )}
      {demoOn && <Demo api={{ ds, run, show, setLab }} onClose={() => setDemoOn(false)} />}
    </div>
  );
}
