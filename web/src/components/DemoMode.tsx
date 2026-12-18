import { useEffect, useRef, useState } from "react";
import { Json, get, post } from "../api";
import type { Selection } from "../App";

// A scripted tour of about 90 seconds. Every step calls the real API; the
// captions describe what the panels then show, not numbers typed in here.

export type DemoApi = {
  ds: string;
  snaps: () => unknown;
  run: (label: string, fn: () => Promise<Json>) => Promise<Json>;
  setSel: (s: Selection) => void;
  setFilter: (f: string) => void;
  refresh: () => void;
};

type Step = { caption: string; seconds: number; act: (api: DemoApi) => Promise<void> };

const DROP_READD: Record<string, string> = { trips: "tip", payments: "card_bin", orders: "status" };
const NONE: Selection = { travel: null, diffFrom: null, diffTo: null };

async function snapshots(ds: string): Promise<Json[]> {
  return (await get(`/api/${ds}/snapshots`)).snapshots;
}

async function examples(ds: string): Promise<string[]> {
  const all = await get("/api/datasets");
  return all.find((d: Json) => d.name === ds)?.example_filters || [];
}

const STEPS: Step[] = [
  {
    caption:
      "A fresh table on local disk: eight appends, each one an atomic commit. The ice core on the left has one band per snapshot.",
    seconds: 9,
    act: async (a) => {
      a.setSel(NONE);
      a.setFilter("");
      await a.run("Load demo data", () => post(`/api/demo/reset?dataset=${a.ds}`));
    },
  },
  {
    caption:
      "Time travel: reading the first snapshot. The file layout shows only the files that existed then; nothing was copied.",
    seconds: 9,
    act: async (a) => {
      const s = await snapshots(a.ds);
      if (s.length) a.setSel({ ...NONE, travel: s[0].snapshot_id });
    },
  },
  {
    caption:
      "A filter on the partition column. The planner rules out whole manifests from their partition bounds before opening any file.",
    seconds: 10,
    act: async (a) => {
      a.setSel(NONE);
      a.setFilter((await examples(a.ds))[0] || "");
    },
  },
  {
    caption:
      "A filter on ordinary columns. Per-file min, max and null counts skip files; open the list to see the reason for each skip.",
    seconds: 10,
    act: async (a) => a.setFilter((await examples(a.ds))[2] || ""),
  },
  {
    caption:
      "Eight threads append at once. Each commit is a put-if-absent on the next version number; losers re-read, validate and retry.",
    seconds: 12,
    act: async (a) => {
      a.setFilter("");
      await a.run("Run 8 writers", () => post(`/api/${a.ds}/lab/writers`, { writers: 8, commits: 5, rows: 50 }));
    },
  },
  {
    caption:
      "A writer killed in the middle of its commit. Readers see the old version or the new one, never a mix; its leftovers wait for cleanup.",
    seconds: 10,
    act: async (a) => {
      await a.run("Kill a writer mid-commit", () => post(`/api/${a.ds}/lab/crash`, { at: 3, after: false }));
    },
  },
  {
    caption:
      "Drop a column, then add one with the same name. It gets a new column id, so the old values never come back: the filter finds no rows.",
    seconds: 11,
    act: async (a) => {
      const col = DROP_READD[a.ds];
      const schema = await get(`/api/${a.ds}/schemas`);
      const cur = schema.schemas.find((s: Json) => s.schema_id === schema.current_schema_id);
      const f = cur.fields.find((x: Json) => x.name === col);
      if (f) {
        await a.run("Drop and re-add a column", () =>
          post(`/api/${a.ds}/schema`, {
            steps: [
              ["drop", col],
              ["add", col, f.type],
            ],
          }),
        );
      }
      a.setFilter(`${col} is not null`);
    },
  },
  {
    caption:
      "Compaction bin-packs small files per partition and commits like any other writer. Same rows, fewer files.",
    seconds: 10,
    act: async (a) => {
      a.setFilter("");
      await a.run("Compact", () => post(`/api/${a.ds}/compact`, {}));
    },
  },
  {
    caption:
      "Expire old snapshots and sweep orphans. Only files that no retained snapshot reaches, and no live commit owns, are deleted.",
    seconds: 9,
    act: async (a) => {
      await a.run("Expire and sweep", () => post(`/api/${a.ds}/expire`, { retain_last: 3 }));
    },
  },
];

export default function DemoMode({ api, onClose }: { api: DemoApi; onClose: () => void }) {
  const [i, setI] = useState(-1);
  const [paused, setPaused] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const apiRef = useRef(api);
  apiRef.current = api;
  const total = STEPS.reduce((n, s) => n + s.seconds, 0);

  useEffect(() => setI(0), []);

  useEffect(() => {
    if (i < 0 || i >= STEPS.length) return;
    STEPS[i].act(apiRef.current).catch(() => {}); // errors already show in the page's alert
  }, [i]);

  useEffect(() => {
    if (paused || i < 0 || i >= STEPS.length) return;
    const t = window.setInterval(() => setElapsed((e) => e + 0.25), 250);
    return () => window.clearInterval(t);
  }, [paused, i]);

  useEffect(() => {
    if (i < 0) return;
    const end = STEPS.slice(0, i + 1).reduce((n, s) => n + s.seconds, 0);
    if (elapsed >= end && i < STEPS.length) setI(i + 1);
  }, [elapsed, i]);

  const done = i >= STEPS.length;
  const step = STEPS[Math.min(Math.max(i, 0), STEPS.length - 1)];

  return (
    <div className="demo" role="dialog" aria-label="Guided demo" aria-live="polite">
      <div className="demo-progress" aria-hidden="true">
        <span style={{ width: `${done ? 100 : Math.min(100, (elapsed / total) * 100)}%` }} />
      </div>
      <p className="demo-step">
        {done ? "That is the tour. Every panel stays live: try your own filters, writers and schema changes." : step.caption}
      </p>
      <div className="demo-controls">
        <span className="muted small">
          {done ? "finished" : `step ${i + 1} of ${STEPS.length}`}, {Math.round(elapsed)} of {total} s
        </span>
        {!done && (
          <button className="btn small ghost" onClick={() => setPaused(!paused)}>
            {paused ? "Resume" : "Pause"}
          </button>
        )}
        <button className="btn small" onClick={onClose}>
          {done ? "Close" : "Stop demo"}
        </button>
      </div>
    </div>
  );
}
