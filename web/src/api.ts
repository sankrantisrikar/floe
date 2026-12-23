// Client for the Floe demo API. Every number on the page comes from here.
//
// In a replay build there is no server: the same calls are answered from a
// recording of real API responses (scripts/record_replay.py), one set per step
// of the guided demo. Nothing is computed or invented on this side.

import { useEffect, useState } from "react";

export type Json = any; // eslint-disable-line @typescript-eslint/no-explicit-any

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

function fail(status: number, body: Json, fallback: string): never {
  const msg = body?.message || body?.detail || fallback;
  throw new ApiError(status, typeof msg === "string" ? msg : JSON.stringify(msg));
}

// Replay ----------------------------------------------------------------------

export const REPLAY = import.meta.env.MODE === "replay";

type Recorded = { status: number; body: Json };
type ReplayState = { gets: Record<string, number>; post?: { key: string; body: Json } };
export type Replay = { recorded_at: string; git_commit: string; bodies: Recorded[]; states: ReplayState[] };

export let replay: Replay | null = null;
let at = 0;

export async function loadReplay(): Promise<void> {
  if (!REPLAY) return;
  const res = await fetch(`${import.meta.env.BASE_URL}replay.json`);
  if (!res.ok) throw new Error(`replay.json: ${res.status}`);
  replay = await res.json();
  at = replay!.states.length - 1; // open on the finished run, ready to explore
}

/** The recorded result of a past step, used to fill panels before the tour runs. */
export const recordedPost = (part: string): Json | null =>
  replay?.states.find((s) => s.post?.key.includes(part))?.post?.body ?? null;

const canonical = (path: string) => {
  const [p, q] = path.split("?");
  if (!q) return p;
  const pairs = [...new URLSearchParams(q)].filter(([, v]) => v !== "").sort((a, b) => a[0].localeCompare(b[0]));
  return pairs.length ? `${p}?${pairs.map(([k, v]) => `${k}=${v}`).join("&")}` : p;
};

async function playback(path: string, init?: RequestInit): Promise<Json> {
  const key = canonical(path);
  if (init?.method !== "POST") {
    const hit = replay!.bodies[replay!.states[at].gets[key]];
    if (!hit) throw new ApiError(404, "This view is not in the recording. Run make demo to explore a live table.");
    if (hit.status >= 400) fail(hit.status, hit.body, String(hit.status));
    return hit.body;
  }
  await new Promise((r) => setTimeout(r, 250));
  // The first recorded call creates the table, so it restarts the run from any point.
  const from = replay!.states[0].post?.key === key ? 0 : at;
  const next = replay!.states[from].post;
  if (next?.key !== key) {
    throw new ApiError(409, "This page plays back a recorded run. Run make demo to do this on a live table.");
  }
  at = from + 1;
  return next.body;
}

// Requests --------------------------------------------------------------------

async function call(path: string, init?: RequestInit): Promise<Json> {
  if (REPLAY) return playback(path, init);
  let res: Response;
  try {
    res = await fetch(path, { ...init, headers: { "Content-Type": "application/json" } });
  } catch {
    throw new ApiError(0, "The API is not answering. Start it with make demo, then reload.");
  }
  const text = await res.text();
  let body: Json = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    fail(res.status, null, `The API sent something that is not JSON (${res.status}).`);
  }
  if (!res.ok) fail(res.status, body, `${res.status} ${res.statusText}`);
  return body;
}

export const get = (path: string) => call(path);
export const post = (path: string, body?: unknown) =>
  call(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

/** GET that follows `path` and `tick`, ignores late answers, and keeps the old data while reloading. */
export function useGet(path: string | null, tick: number) {
  const [state, setState] = useState<{ path: string | null; data: Json | null; error: string | null }>({
    path: null,
    data: null,
    error: null,
  });
  useEffect(() => {
    if (path == null) return;
    let live = true;
    get(path)
      .then((data) => live && setState({ path, data, error: null }))
      .catch((e) => live && setState({ path, data: null, error: e.message }));
    return () => {
      live = false;
    };
  }, [path, tick]);
  return { data: path == null ? null : state.data, error: path == null ? null : state.error, stale: state.path !== path };
}

// Types -----------------------------------------------------------------------

export type Snapshot = {
  snapshot_id: string; // 62-bit: a string, because a JavaScript number would round it
  parent_id: string | null;
  sequence: number;
  timestamp_ms: number;
  operation: string;
  schema_id: number;
  current: boolean;
  summary: Record<string, number>;
};

export type HistoryEntry = {
  version: number;
  operation?: string;
  commit_id?: string;
  snapshot_id?: string | null;
  timestamp_ms?: number;
  detail?: Record<string, Json>;
  schema_id?: number;
  metadata?: string;
};

export type FloeEvent = { seq: number; dataset: string; kind: string; ts_ms: number; thread: string; [k: string]: Json };

export type Run = (label: string, fn: () => Promise<Json>) => Promise<Json>;

export function subscribe(onEvents: (e: FloeEvent[]) => void): () => void {
  if (REPLAY) return () => {};
  let ws: WebSocket | null = null;
  let closed = false;
  const open = () => {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/api/ws`);
    ws.onmessage = (m) => onEvents(JSON.parse(m.data).events);
    ws.onclose = () => {
      if (!closed) setTimeout(open, 1000);
    };
  };
  open();
  return () => {
    closed = true;
    ws?.close();
  };
}

// Formatting --------------------------------------------------------------------

export const fmtBytes = (n: number | null | undefined) => {
  if (n == null) return "?";
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
};

export const fmtInt = (n: number | null | undefined) => (n == null ? "?" : n.toLocaleString("en-US"));

export const plural = (n: number, one: string, many = `${one}s`) => `${fmtInt(n)} ${n === 1 ? one : many}`;

export const fmtTime = (ms: number) =>
  new Date(ms).toLocaleTimeString("en-US", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });

export const fmtCell = (v: Json): string => {
  if (v == null) return "null";
  if (typeof v === "string" && /^\d{4}-\d\d-\d\dT/.test(v)) return v.replace("T", " ");
  return String(v);
};
