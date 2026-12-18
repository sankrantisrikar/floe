// Thin client for the Floe demo API. Every number on the page comes from here.

export type Json = any; // eslint-disable-line @typescript-eslint/no-explicit-any

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call(path: string, init?: RequestInit): Promise<Json> {
  const res = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
  });
  const text = await res.text();
  const body = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const msg = body?.message || body?.detail || `${res.status} ${res.statusText}`;
    throw new ApiError(res.status, typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return body;
}

export const get = (path: string) => call(path);
export const post = (path: string, body?: unknown) =>
  call(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

export type Snapshot = {
  snapshot_id: number;
  parent_id: number | null;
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
  snapshot_id?: number | null;
  timestamp_ms?: number;
  detail?: Record<string, Json>;
  schema_id?: number;
  metadata?: string;
};

export type FloeEvent = {
  seq: number;
  dataset: string;
  kind: string;
  ts_ms: number;
  thread: string;
  [k: string]: Json;
};

export function subscribe(onEvents: (e: FloeEvent[]) => void): () => void {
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

export const fmtBytes = (n: number | null | undefined) => {
  if (n == null) return "?";
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
};

export const fmtInt = (n: number | null | undefined) => (n == null ? "?" : n.toLocaleString("en-US"));

export const fmtTime = (ms: number) =>
  new Date(ms).toLocaleTimeString("en-US", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });

export const shortId = (id: number | string) => String(id).slice(-6);
