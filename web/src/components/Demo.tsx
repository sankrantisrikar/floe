import { useEffect, useRef, useState } from "react";
import { Json, REPLAY, get, post } from "../api";
import type { Tab } from "../App";
import type { Lab } from "./WritersPanel";

// The guided tour: about 75 seconds. Every step calls the real API (or, in the
// static site, plays back recorded answers). Captions say what to look at; the
// numbers are in the panels.

export type DemoApi = {
  ds: string;
  run: (label: string, fn: () => Promise<Json>) => Promise<Json>;
  show: (v: { tab: Tab; viewed?: string | null; from?: string | null }) => void;
  setLab: (l: Lab) => void;
};

type Step = { title: string; caption: string; seconds: number; act: (a: DemoApi) => Promise<void> };

// The calls below are recorded by scripts/record_replay.py; keep the two in step.
const RENAME: Record<string, [string, string, string]> = {
  trips: ["fare", "fare_usd", "tip"],
  payments: ["amount", "amount_usd", "card_bin"],
  orders: ["total", "total_usd", "region"],
};

const firstSnapshot = async (ds: string) => (await get(`/api/${ds}/snapshots`)).snapshots[0].snapshot_id;

let race: Json = null;

const STEPS: Step[] = [
  {
    title: "Create a table",
    caption: "Four appends to plain Parquet files on local disk. Each one is an atomic commit and a new version.",
    seconds: 9,
    act: async (a) => {
      a.setLab(null);
      a.show({ tab: "table" });
      await a.run("Creating the table", () => post(`/api/demo/reset?dataset=${a.ds}`, { batches: 4, rows: 500 }));
    },
  },
  {
    title: "Two writers, one row",
    caption: "Both read the same version, change the same row and claim the next version together. One wins. The other is refused, so no update is silently lost.",
    seconds: 14,
    act: async (a) => {
      a.show({ tab: "writers" });
      race = await a.run("Racing two updates", () => post(`/api/${a.ds}/lab/race`, { scenario: "same_row" }));
      a.setLab({ kind: "race", data: race });
    },
  },
  {
    title: "What changed",
    caption: "Comparing the snapshots before and after: a whole file was replaced, but only one cell is different.",
    seconds: 9,
    act: async (a) => {
      const w: Json = Object.values(race.writers).find((x: Json) => x.outcome === "committed");
      a.show({ tab: "changes", viewed: w.snapshot_id, from: race.base_snapshot_id });
    },
  },
  {
    title: "Four writers at once",
    caption: "Appends do not conflict, so a writer that loses a claim rebases and tries the next version. Every version has exactly one winner.",
    seconds: 13,
    act: async (a) => {
      a.show({ tab: "writers" });
      const data = await a.run("Running 4 writers", () => post(`/api/${a.ds}/lab/writers`, { writers: 4, commits: 3, rows: 50 }));
      a.setLab({ kind: "writers", data });
    },
  },
  {
    title: "Change the schema",
    caption: "Rename one column; drop another and add it back. Columns have permanent ids, so the rename keeps its data and the new column starts empty.",
    seconds: 10,
    act: async (a) => {
      const [old, now, readd] = RENAME[a.ds];
      const s = await get(`/api/${a.ds}/schemas`);
      const type = s.schemas.find((x: Json) => x.schema_id === s.current_schema_id).fields.find((f: Json) => f.name === readd).type;
      await a.run("Changing the schema", () =>
        post(`/api/${a.ds}/schema`, { steps: [["rename", old, now], ["drop", readd], ["add", readd, type]] }),
      );
      a.show({ tab: "changes" });
    },
  },
  {
    title: "Go back in time",
    caption: "The first snapshot, still readable with its original columns and values. Old files are never modified, so nothing had to be copied.",
    seconds: 9,
    act: async (a) => a.show({ tab: "table", viewed: await firstSnapshot(a.ds) }),
  },
  {
    title: "The evidence",
    caption: "Results of the last full test run and benchmarks, read from files in the repository. The known limits are listed with them.",
    seconds: 11,
    act: async (a) => a.show({ tab: "evidence" }),
  },
];

const TOTAL = STEPS.reduce((n, s) => n + s.seconds, 0);

export default function Demo({ api, onClose }: { api: DemoApi; onClose: () => void }) {
  const [i, setI] = useState(0);
  const [left, setLeft] = useState(STEPS[0].seconds);
  const [paused, setPaused] = useState(false);
  const [ready, setReady] = useState(false);
  const apiRef = useRef(api);
  apiRef.current = api;
  const started = useRef(-1);
  const done = i >= STEPS.length;

  useEffect(() => {
    if (done || started.current === i) return; // React runs effects twice in development
    started.current = i;
    setReady(false);
    STEPS[i]
      .act(apiRef.current)
      .catch(() => {
        // The page already shows the error; stop here so it can be read.
        setPaused(true);
      })
      .finally(() => setReady(true));
  }, [i, done]);

  // The clock runs only while the step's result is on screen.
  useEffect(() => {
    if (paused || done || !ready) return;
    const t = window.setInterval(() => setLeft((x) => x - 0.25), 250);
    return () => window.clearInterval(t);
  }, [paused, done, ready]);

  const go = (n: number) => {
    setI(n);
    setLeft(STEPS[n]?.seconds ?? 0);
  };
  useEffect(() => {
    if (!done && left <= 0) go(i + 1);
  });

  const spent = STEPS.slice(0, i).reduce((n, s) => n + s.seconds, 0) + (done ? 0 : STEPS[i].seconds - left);

  return (
    <div className="demo" role="region" aria-label="Guided demo">
      <div className="demo-progress" aria-hidden="true">
        <span style={{ width: `${(spent / TOTAL) * 100}%` }} />
      </div>
      <div className="demo-body">
        <div className="demo-text" aria-live="polite">
          <strong>{done ? "That is the tour" : STEPS[i].title}</strong>
          <p>
            {done
              ? REPLAY
                ? "Open any commit in the list to explore the recorded table."
                : "Everything stays live. Race your own writers, change the schema or try a filter."
              : STEPS[i].caption}
          </p>
        </div>
        <div className="demo-controls">
          <span className="muted">{done ? "" : `Step ${i + 1} of ${STEPS.length}${REPLAY ? ", recorded" : ""}`}</span>
          {!done && (
            <>
              <button className="btn" onClick={() => setPaused(!paused)}>
                {paused ? "Resume" : "Pause"}
              </button>
              <button className="btn primary" onClick={() => go(i + 1)} disabled={!ready}>
                Next
              </button>
            </>
          )}
          <button className="btn" onClick={onClose}>
            {done ? "Close" : "Stop"}
          </button>
        </div>
      </div>
    </div>
  );
}
